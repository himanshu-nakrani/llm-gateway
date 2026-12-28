# Intelligent LLM Gateway / Router — Specification

| Field | Value |
|---|---|
| Status | Draft for implementation; no measured results claimed |
| Owner | Himanshu Nakrani (solo builder) |
| Stack | FastAPI (Python), Next.js (admin/ops UI), Postgres (+ pgvector where noted), Redis, Google ADK / MCP at the edges |
| First clients | `ai-sre-agent` (replay client), Aegis (per-node model selection), `llm-eval-platform` (quality floors), Sourceful (RAG BYOK, later), `multi-agent-execution` (per-run cost reservation, later) |
| MVP shape | Two endpoints, one text API, exact caching, rule-based policy |

> Targets in this document are targets, not results. Every number labelled
> *target* must be reported with its denominator, dataset split, and whether
> it came from a live provider or the local simulator (§11).

---

## 1. Problem and users

An application owner wants a predictable bill and fast answers without rewriting the app every time a model changes, a price moves, or a provider degrades. A platform team wants route, cost, and quality visibility: which model served which request, why, at what cost, and what was rejected.

Today those decisions are usually buried in application code (`if cheap: use small model`), in a provider SDK's fallback list, or in an invoice discovered at month end. When quality drops or spend spikes, nobody can reconstruct whether the cause was a model swap, a cache leak across tenants, a retry storm, or a budget that was checked but never reserved.

**The gateway makes routing decisions visible and reversible.** A developer names a *policy*, not a model. The gateway decides — under tenant, data-class, budget, deadline, and quality constraints — which eligible endpoint serves the request, records why the others did not, reserves the money before it spends it, and can roll a policy revision back without a client redeploy.

### Users

1. **Application developer** — integrates one client library / one HTTP API, selects a policy name (`faq-public`, `sre-diagnosis`, `extraction-strict`), sets `max_output_tokens` and a first-token deadline, streams the answer. Never picks a provider model, never handles provider keys.
2. **Tenant / policy admin** — maps a policy to eligible models, budgets, deadlines, data-class rules, and quality floors; publishes revisions to a small cohort first; rolls back.
3. **Operator (platform)** — watches per-tenant requests, errors, cache hits, TTFT, full latency, and spend; opens a request inspector that explains the selected model and why each alternative was excluded.
4. **Evaluator** — replays a labelled set through the gateway and through baselines, and reads cost-per-successful-response, not just raw spend.

### Why now, in this portfolio

- **Aegis** already does per-node provider/model selection via LiteLLM with a cost breakdown, and its roadmap wants hard budgets. Aegis is a *consumer* of routing decisions; this gateway is where those decisions become a shared, auditable service instead of per-workbench logic.
- **`ai-sre-agent`** is the first real client: replay its incident set through the gateway and compare accuracy, duration, and cost per correct diagnosis across policies. That gives the gateway a workload where "cheaper but wrong" is measurable.
- **`llm-eval-platform`** supplies quality floors/gates; the gateway consumes a floor per task type and must not route below it to save money.
- **Sourceful** (RAG, BYOK) and **`multi-agent-execution`** (cost reservation per run) are later consumers of the same eligibility and reservation primitives — not MVP scope, but the data model must not preclude them.

## 2. Non-goals

- **Not a general API-management platform.** No arbitrary HTTP proxying, request transformation DSL, or plugin marketplace.
- **Not a learned router in the MVP.** Learned routing is an experiment (§8.1) that must beat rules on held-out data or be discarded.
- **No semantic cache in the MVP.** Exact caching only; semantic reuse is a later, separately gated feature (§8.2).
- **No batch inference, no multi-region active-active, no fine-tuning, no prompt-authoring UI.** Deferred explicitly (§3.3).
- **No silent quality trading.** The gateway never routes below a policy's quality floor, never relaxes a data-class rule, and never falls back to an endpoint the policy did not make eligible — even to stay up (§8.4).
- **Not a billing system of record for invoicing customers.** It is a budget ledger and cost-attribution record; invoicing, tax, and payments are out.
- **No provider-key custody for end users in the MVP** (Sourceful BYOK is a sibling concern; gateway keys are operator-managed, §10).

## 3. Scope

### 3.1 MVP

- Two provider endpoints behind adapters (one low-cost, one strong; at least one private/permitted-only endpoint in tests via simulator).
- One text generation API (`POST /v1/generate`), streaming and non-streaming.
- Rule-based policy: eligibility filter → quality-floor + deadline check → cheapest eligible.
- Exact-match cache, opt-in, deterministic read-only requests only.
- Atomic budget reservation + settlement ledger in Postgres.
- Decision records + request inspector; per-tenant ops aggregates.
- Policy revisions with cohort publish and rollback.
- Local provider simulator for load/failure testing.

### 3.2 Later (only with evidence)

Learned routing, semantic cache on a public FAQ set, batch inference, multi-region, per-run reservation API for `multi-agent-execution`, BYOK key scopes for Sourceful, MCP tool-call routing beyond eligibility checks.

### 3.3 Deferred means deferred

Each deferred item needs its own gate in §11 before it ships. "The code can support it" is not a reason to enable it.

## 4. Scenarios

### 4.1 Worked request — public FAQ, cacheable

A short public FAQ question arrives under policy `faq-public` with a 1.5 s first-token target. Two routes pass the capability filter (tenant policy, data class `public`, region, context length, no tools, plain-text output). The low-cost endpoint is healthy (circuit closed, rolling TTFT inside the deadline) and its validation score clears the FAQ quality floor from `llm-eval-platform`, so it is selected. The decision record lists both routes, the winner's estimated cost, and the loser's exclusion/selection reason (`higher_estimated_cost`, not `ineligible`). If an exact cache entry exists for this tenant/scope/policy/data-version, it is served only *after* the same eligibility checks pass (§8.2).

### 4.2 Same shape, customer-specific text — no shared cache

A similar request containing customer-specific text is classified `data_class=customer` (server-side; a client label can only raise restriction, §7.4). It bypasses the shared FAQ cache entirely — cache lookup is not even attempted for that class under this policy — and routes only to endpoints permitted for customer data. A cache hit from §4.1 must be impossible here, and the test suite proves it (§11.4).

### 4.3 Only permitted endpoint is down — explicit failure

A request whose policy permits exactly one private endpoint arrives while that endpoint's circuit is open. The gateway returns an explicit availability error (`503`, reason `no_eligible_endpoint_available`) rather than silently using a public endpoint. Availability never overrides eligibility.

### 4.4 Budget edge — concurrent final requests

Two requests race for the last unit of a tenant's remaining budget. Exactly one reservation succeeds; the other is refused before dispatch with `429` (`budget_exceeded`) and no provider call is made. No overdraft, no check-then-spend race (§8.3).

### 4.5 Mid-stream provider failure

Tokens have already been streamed to the client when the provider connection drops. The client receives the tokens already sent plus one terminal `interrupted` event. The gateway does **not** retry into a second completion appended to the same stream (§5, GW-03).

### 4.6 Policy rollback

Admin publishes policy revision 12 to a 5% cohort; error rate rises. Admin restores revision 11 as current. New requests use 11 with no client redeploy; requests already in flight finish pinned to 12 and say so in their decision record.

### 4.7 SRE replay (first client)

`ai-sre-agent` replays its incident set under three policies (strongest eligible, cheapest eligible, gateway router). The comparison is accuracy, duration, and **cost per correct diagnosis** — including failed attempts — not cost per request.

## 5. Functional requirements and acceptance criteria

### GW-01 — Eligibility before scoring and before cache

Eligibility is evaluated on: tenant policy, data class, allowed regions, context length (input + `max_output_tokens` ≤ endpoint limit), tool support, and output-format/schema support. This filter runs **before** ranking and **before** any cache lookup.

- *AC:* A request that no endpoint can legally serve returns a reason code per excluded endpoint (`data_class_not_permitted`, `region_not_allowed`, `context_too_long`, `tools_unsupported`, `schema_unsupported`, `policy_excludes_endpoint`) and makes zero provider calls.
- *AC:* A cached response is never served for a request that would fail eligibility today (e.g. policy revision removed that endpoint/class).
- *AC:* Eligibility uses server-resolved tenant and policy revision, never client-supplied tenant identity.

### GW-02 — Spend: reserve, refuse, reconcile

Before dispatch, the gateway atomically reserves the maximum estimated charge for the attempt. If the reservation would exceed remaining budget, the request is refused before any provider call. After the attempt, the reservation is reconciled against recorded usage (provider-reported tokens × versioned price table).

- *AC:* Concurrent reservations cannot overdraw a budget (§4.4 test).
- *AC:* Every attempt has exactly one settlement; a fallback attempt needs its own reservation (§8.3).
- *AC:* Ambiguous charges (timeout after dispatch, missing usage) stay `held` until reconciliation — never silently released or double-counted.
- *AC:* If the budget store is unavailable, new paid calls are declined (`503 budget_store_unavailable`), not dispatched unreserved.

### GW-03 — Streaming integrity

One request produces one ordered stream. If the provider disconnects after visible output, the stream ends with a terminal interruption event; a second completion is never appended.

- *AC:* SSE events carry a monotonic sequence number; gaps/duplicates are detectable by the client (§7.2).
- *AC:* Pre-first-token timeout may retry once on another eligible endpoint within the original deadline; post-first-token failure may not (§8.5).
- *AC:* A tool side effect is never auto-repeated by a retry.

### GW-04 — Decision records and inspection

Every request records: policy name + revision, selected route, cache status (`hit`/`miss`/`bypassed`/`not_attempted` + reason), each attempt (endpoint, outcome, latency, usage, cost), and exclusion reasons for non-selected eligible/ineligible routes.

- *AC:* Only the owning tenant can inspect its own request (`GET /v1/requests/{id}`); another tenant gets `404` (not `403`, to avoid existence leaks), operators see aggregates by default and need an explicit, audited elevation for a single request.
- *AC:* The inspector answer for §4.1 names the winner and why each other route lost or was excluded, from the stored record — not recomputed.

### GW-05 — Policy publish and rollback

A policy revision can be published to a small cohort (by tenant or by deterministic percentage of request IDs) and the prior revision restored without client redeploy. In-flight requests stay pinned to the revision they started with.

- *AC:* Rollback takes effect for new requests within one policy-cache TTL (target ≤ 5 s) and is itself recorded as an auditable event.
- *AC:* A decision record always names the revision that actually served it, including during a cohort split.

### Cross-cutting requirements

- **Idempotency:** `Idempotency-Key` on `POST /v1/generate`; replaying the same key + same body returns the original request record, never a second charge. Same key + different body → `409`.
- **Errors:** stable machine-readable codes (§7.3) with a correlation ID on every response, success or failure.
- **Events:** internal decision/attempt/settlement events have a stable ID, schema version, per-request sequence, and trace ID (§6.3).

## 6. Architecture

### 6.1 Components

- **Gateway API (FastAPI, stateless containers).** Auth, policy resolution, eligibility, ranking, reservation, dispatch, streaming, settlement. Horizontally scalable; no in-process state that correctness depends on.
- **Policy store (Postgres).** Versioned policies, cohort assignments, quality floors, price table versions. Read-through cache with short TTL; revision pinned per request at admission.
- **Budget ledger (Postgres).** Budgets, reservations, settlements. The only writer of money state; transactional (§8.3).
- **Redis.** Short-lived rate/quota counters, endpoint health windows (rolling TTFT/error), circuit-breaker state, tenant-scoped exact cache. Redis loss degrades caching/health precision; it must never lose money state or admit an ineligible route.
- **Provider adapters.** One adapter per endpoint behind a common interface (generate, stream, usage reporting, error classification). LiteLLM is the reference for adapter shape, cooldowns, and fallback semantics (§8.6) — whether it is the implementation or the spec for our own thin adapters is decided in §8.6, but **retry ownership lives in exactly one layer**: the gateway. Adapters do not retry on their own.
- **Ops/admin UI (Next.js).** Policy editor (diff + cohort publish + rollback), per-tenant aggregates, request inspector. Read-mostly; all mutations go through the same admin API the tests use.
- **Provider simulator.** Local fake endpoints with scripted latency, 429s, 5xx, mid-stream disconnects, and usage payloads. Load and failure tests run against it; live-provider runs are reported separately (§11.5).
- **Edges (not core):** Google ADK agents and MCP tools call the gateway as clients; tool *eligibility* is checked by the gateway, tool *execution* stays with the caller. Aegis calls the gateway per node instead of holding its own provider logic, once hard budgets land.

### 6.2 Request flow

```mermaid
flowchart TD
    A[Client: policy + input + deadline] --> B[Auth: resolve tenant/roles server-side]
    B --> C[Pin policy revision - cohort aware]
    C --> D[Validate + classify task<br/>declared intent + validated features]
    D --> E{Eligibility filter<br/>tenant, data class, region,<br/>context, tools, schema}
    E -- none qualifies --> F[403/503 + per-endpoint reason codes<br/>zero provider calls]
    E -- eligible set --> G{Exact cache allowed<br/>and hit?}
    G -- hit --> H[Serve cached, record decision<br/>cache=hit, no reservation]
    G -- miss / bypassed --> I[Rank eligible: quality floor,<br/>rolling TTFT vs deadline, est. cost]
    I --> J[Atomically reserve max est. charge]
    J -- exceeds budget --> K[429 budget_exceeded<br/>no dispatch]
    J -- reserved --> L[Dispatch to selected endpoint]
    L --> M{First token within<br/>deadline?}
    M -- yes --> N[Stream ordered events<br/>settle on recorded usage]
    M -- timeout / transient, pre-stream --> O{Retry budget left<br/>and another eligible endpoint?}
    O -- yes --> P[Release/void attempt reservation<br/>re-rank, new reservation, one retry]
    P --> L
    O -- no --> Q[Terminal failure event<br/>settle/void per attempt outcome]
    M -- failure after visible output --> R[Terminal interrupted event<br/>never append second completion]
```

### 6.3 Data flow and eventing

Admission → decision record (created before dispatch, updated per attempt) → attempt events → settlement. Events are append-only rows (outbox pattern in Postgres) with `event_id`, `schema_version`, `request_id`, per-request `sequence`, and `trace_id`, so the inspector, aggregates, and eval replay all read the same facts. Aggregates (per-tenant requests/errors/cache/TTFT/ latency/spend) are derived from these records, never from a second counting path that can drift.

## 7. API contracts

Base conventions (shared across sibling projects): tenant and roles are resolved server-side from auth; `Idempotency-Key` on mutating calls; errors use `400/401/403/404/409/422/429/503` with a correlation ID; events carry stable ID/schema/sequence/trace.

### 7.1 `POST /v1/generate`

```http
POST /v1/generate
Authorization: Bearer <gateway-key>
Idempotency-Key: 9f1c…            # required for non-streaming; recommended always
Content-Type: application/json

{
  "policy": "faq-public",
  "input": "How do I reset my password?",
  "max_output_tokens": 250,
  "first_token_ms": 1500,
  "stream": false,
  "data_class_hint": "public",       // may only raise restriction, §7.4
  "tools": [],                        // declared tool specs, if any
  "response_schema": null             // JSON Schema, if structured output
}
```

```json
{
  "request_id": "req_01J…",
  "route": { "endpoint": "low-cost-a", "model": "<provider-model-id>" },
  "decision": {
    "policy": "faq-public", "policy_revision": 11,
    "task_type": "faq",
    "eligible": ["low-cost-a", "strong-b"],
    "excluded": [{ "endpoint": "private-c", "reason": "data_class_not_permitted" }],
    "selected_reason": "cheapest_eligible_above_quality_floor"
  },
  "cache": { "status": "miss" },
  "output": "…",
  "usage": { "input_tokens": 1000, "output_tokens": 212,
             "estimated_reserved_usd": "0.004000", "settled_usd": "0.003696" },
  "correlation_id": "corr_01J…"
}
```

Money is decimal strings, never floats. `usage` is present on success and on any failure where an attempt may have been charged.

### 7.2 Streaming (`"stream": true`, SSE)

```text
event: decision   data: {"request_id":"req_…","route":{…},"cache":{"status":"miss"},"sequence":0}
event: token      data: {"text":"…","sequence":1}
event: token      data: {"text":"…","sequence":2}
event: done       data: {"usage":{…},"finish_reason":"stop","sequence":3}
```

Terminal events are exactly one of `done`, `interrupted` (post-output provider failure, GW-03), or `error` (pre-output failure with a §7.3 code). No event follows a terminal event. Sequence numbers are monotonic per request; the `decision` event is first so a client can log the route before tokens arrive.

### 7.3 Errors

| HTTP | Code | Meaning |
|---|---|---|
| 400 | `invalid_request` | Malformed body / unknown field |
| 401 | `unauthenticated` | Missing/invalid gateway key |
| 403 | `policy_denied` | No endpoint eligible under policy (GW-01), or admin role required |
| 404 | `not_found` | Unknown policy, or request not owned by caller (GW-04) |
| 409 | `idempotency_conflict` / `revision_conflict` | Key reuse with different body; stale policy revision on publish |
| 422 | `unprocessable` | Schema/tool spec fails validation; context exceeds every endpoint |
| 429 | `budget_exceeded` / `quota_exceeded` | Reservation would exceed budget; rate quota |
| 503 | `no_eligible_endpoint_available` / `budget_store_unavailable` / `provider_unavailable` | Eligible set exists but is down (§4.3); ledger down (GW-02); transient provider failure with no retry left |

Error body: `{ "error": { "code": "…", "message": "…", "reasons": […] }, "correlation_id": "…" }`. `reasons` carries per-endpoint exclusion codes where relevant; messages never echo prompt content or provider keys.

### 7.4 Sensitivity labels

A client may send `data_class_hint` to *increase* restriction (`public → customer → regulated`). It can never relax server policy: if the server classifies higher than the hint, the server wins; if the hint is higher, the hint wins. The effective class is stored in the decision record.

### 7.5 `GET /v1/requests/{id}`

Owner-only (GW-04). Returns the full decision record: policy revision, task type, eligible/excluded with reasons, cache status + reason, attempts (ordinal, endpoint, outcome, TTFT, total latency, usage, reserved/settled), and final status. No prompt/response body by default (§10); bodies are returned only if the tenant's logging policy stored them and the caller is the owner.

### 7.6 `PUT /v1/policies/{name}` (admin)

Body: full policy document (eligible endpoints, data-class rules, regions, budget reference, deadlines, quality floors per task type, cache opt-in, cohort) plus `base_revision` (the revision the editor read). Response: new revision number. Stale `base_revision` → `409 revision_conflict`. Publishing to a cohort and rollback are explicit fields (`cohort_percent`, `activate_revision`), never side effects of an edit.

## 8. Key algorithms and decisions

### 8.1 Routing: rules first, learned only if it earns it

**Task classification** uses declared intent (policy/task hint) plus validated features — input token count, tool count, schema complexity — never an unvalidated model guess for a safety-relevant decision. Unknown/unclassifiable tasks route to an approved general model under the policy, not to the cheapest endpoint.

**Selection:** among eligible endpoints, keep those whose validation score for the task type clears the policy's quality floor (sourced from `llm-eval-platform`) and whose rolling TTFT fits the request deadline; pick the cheapest by estimated cost (§8.3). Ties break by lower rolling error rate, then endpoint name (deterministic, testable).

Alternatives considered:

- **Learned router** (predict quality/cost per endpoint from request features). Deferred: it must beat rules on the held-out split (§11) by a pre-registered margin, with per-task breakdowns, or rules stay. A router that cannot explain exclusions also breaks GW-04 unless it emits reason codes — a hard requirement, not a nice-to-have.
- **Cascade with verifier** (cheap model first, verify, escalate on failure). Attractive for extraction/FAQ, but it doubles latency on escalation, complicates streaming (output already visible), and needs a verifier whose own cost/error rate is counted. Candidate experiment after MVP for non-streaming structured tasks only; verifier cost included in cost-per-success.
- **Static model per policy** (no ranking). The baseline to beat; it is what Aegis per-node selection effectively does today.

### 8.2 Caching: exact now, semantic later and separately

Exact cache key: `(tenant, access_scope, normalized_request, policy_name + revision-relevant fields, data_version, sampling_settings, response_schema)`. Opt-in per policy, deterministic settings only (temperature 0 or seed-pinned), read-only requests only (no tools with side effects). Eligibility (GW-01) is checked before lookup, so a policy change can invalidate by construction. Entries carry TTL and the data version they were computed under; a data version bump makes old entries unreachable, not merely stale.

Semantic cache is **not** in the MVP. Later, on a separate public-FAQ set only, with hard checks before reuse: entities, dates, numbers, and negation must match; any mismatch is a miss. Cross-tenant semantic hits are forbidden by construction (tenant in key), and §11.4 requires a zero-cross-tenant-hit test before it can be enabled for anyone.

### 8.3 Money: reservation and settlement accounting

Estimated maximum charge per attempt, from input tokens + `max_output_tokens` × the versioned price table. Worked example: 1,000 input / 250 output tokens at $2 / $8 per million → reserve `1000×2/1e6 + 250×8/1e6 = $0.004`. The reservation is taken atomically against the tenant budget in Postgres (single transaction: check remaining ≥ estimate, insert reservation, decrement available). Refusal (`429`) happens before dispatch, always.

Settlement reconciles the reservation against recorded usage: settle actual, release the difference. A fallback attempt takes its **own** reservation before dispatch; the failed attempt settles/voids on its own outcome. Ambiguous outcomes (dispatched, then timeout, no usage) stay `held` and count against available budget until reconciliation (provider usage report or operator resolution with audit note) — the safe direction for a budget.

Ledger invariants (§9): one settlement per attempt; settled ≤ reserved unless a documented price-table correction applies; sum of settlements for a tenant period never exceeds budget + explicitly approved overage (default: none).

### 8.4 Health, circuit breaker, and fallback discipline

Per endpoint: rolling TTFT and error windows in Redis; circuit breaker opens after **5 consecutive transient failures**, stays open **30 s**, then admits **one** recovery probe (half-open); probe success closes, failure re-opens. Client errors (4xx from provider caused by the request) do not trip the breaker; 429/5xx/timeouts do, with 429 also honouring `Retry-After` as a cooldown floor.

Fallback is narrow: pre-stream timeout/transient failure → **one** retry on another *eligible* endpoint, inside the original deadline and retry budget, with its own reservation. No fallback to an ineligible endpoint, no fallback after visible output (GW-03), no auto-repeat of a tool side effect, no retry owned by the adapter layer (§6.1). If no eligible endpoint is available, the client gets §4.3's explicit `503`, not a quiet downgrade.

### 8.5 Deadlines

`first_token_ms` is a budget, not a hint: ranking prefers endpoints whose rolling TTFT fits it; dispatch timeout is set from the remaining budget; a retry inherits the *original* deadline, so worst-case latency is bounded by what the client asked for. Requests that cannot plausibly meet the deadline on any eligible endpoint still dispatch to the best eligible endpoint unless policy says `fail_fast_on_deadline` — that choice is per policy and recorded.

### 8.6 Build vs LiteLLM / OpenRouter / Portkey

LiteLLM (router, cooldowns, fallbacks, many adapters), OpenRouter (hosted multi-model access), and Portkey (hosted gateway, guardrails, observability) all solve adjacent problems well. Using one as the *whole* answer would make this project a configuration exercise and would not produce the portfolio evidence in §12.

Decision: **build the decision/ledger layer; reuse adapter plumbing where it is genuinely commodity.** LiteLLM is the reference implementation to study — and, if adopted, it sits *below* eligibility, reservation, and decision recording, with its own retries/fallbacks disabled so retry ownership stays in one layer. Hosted gateways are comparators in evaluation write-ups, not dependencies: tenant data-class routing and an atomic budget ledger under our own invariants are the point.

**What is actually differentiated** (and therefore what must be demonstrably correct): (1) eligibility-before-cache with per-endpoint reason codes, (2) atomic budget reservation/settlement that cannot overdraw under concurrency, (3) decision records that explain selection *and* exclusion and survive rollback. If those three are not visibly better than a LiteLLM config, the project has not made its case.

## 9. Data model

Postgres is the system of record. Core tables (columns abbreviated; all have `created_at`, and money columns are `numeric`, never float):

| Table | Key columns | Notes |
|---|---|---|
| `tenant` | `id` PK, `name`, `status` | Server-resolved from auth; never client-supplied |
| `route_policy` | `(name, revision)` PK, `document jsonb`, `cohort_percent`, `is_current`, `created_by` | Immutable revisions; rollback flips `is_current`/cohort, never edits history |
| `endpoint` | `id` PK, `provider`, `model`, `regions[]`, `data_classes[]`, `max_context`, `supports_tools`, `supports_schema` | Capability facts eligibility checks against |
| `price_table` | `(endpoint_id, version)` PK, `input_per_mtok`, `output_per_mtok`, `effective_from` | Versioned; reservations record the version used |
| `budget` | `(tenant_id, period)` PK, `limit_usd`, `available_usd` | Updated only inside reservation/settlement transactions |
| `request` | `id` PK, `tenant_id`, `policy_name`, `policy_revision`, `task_type`, `data_class`, `status`, `idempotency_key`, `cache_status`, `correlation_id` | Unique `(tenant_id, idempotency_key)` |
| `attempt` | `(request_id, ordinal)` PK, `endpoint_id`, `outcome`, `ttft_ms`, `latency_ms`, `input_tokens`, `output_tokens`, `cost_usd` | One row per dispatch, including failures |
| `reservation` | `id` PK, `attempt_id` FK unique, `state` (`held`/`settled`/`voided`), `reserved_usd`, `settled_usd`, `price_version` | One reservation per attempt |
| `decision_exclusion` | `(request_id, endpoint_id)` PK, `reason_code` | Why each non-selected endpoint lost/was excluded |
| `event_outbox` | `event_id` PK, `request_id`, `sequence`, `schema_version`, `type`, `payload jsonb`, `trace_id` | Append-only; unique `(request_id, sequence)` |
| `quality_floor` | `(task_type, endpoint_id, eval_run_id)` PK, `score`, `dataset_version` | Imported from `llm-eval-platform`; floors cite their eval run |

pgvector is reserved for the later semantic-cache experiment (public FAQ embeddings only) and is not on the MVP critical path.

**Ledger invariants** (enforced by constraints + transactions, tested in §11.4): one settlement per attempt (`reservation.attempt_id` unique, state transitions `held → settled|voided` only); `available_usd` never negative; sum(`held` + `settled`) per budget ≤ `limit_usd`; every `attempt` with `outcome=dispatched` has exactly one reservation; idempotent replay creates no new `request`, `attempt`, or `reservation` rows.

## 10. Security and privacy

- **Tenant isolation:** tenant derived from the gateway key server-side; cache keys, budgets, decision records, and aggregates are tenant-scoped. Cross-tenant cache hits and cross-tenant request inspection are tested as zero-tolerance failures (§11.4).
- **Data-class routing:** `public` / `customer` / `regulated` classes map to permitted endpoints/regions in policy; eligibility enforces before cache and before dispatch; client hints only raise restriction (§7.4).
- **Prompt/response logging:** off by default. Decision records store metadata (tokens, route, reasons), not bodies. If a tenant opts into body logging for debugging, it is tenant-scoped, retention-bounded, redacted for secrets, and never used for cache keys beyond the normalized-request hash.
- **Key management:** provider keys live in a secret manager, injected into gateway containers, never returned by any API, never in decision records or logs. Gateway keys are per-tenant, hashed at rest, rotatable, and scoped (`generate` vs `admin`). Admin policy writes require the admin scope and are audit-logged with actor + base revision.
- **Abuse controls:** per-tenant rate quotas (Redis counters) in addition to budgets; max input size and `max_output_tokens` caps per policy; tool specs validated, tool execution never performed by the gateway.
- **Operator access:** aggregates by default; single-request inspection by an operator requires explicit elevation, is time-boxed, and is audit-logged (GW-04).

## 11. Evaluation plan

### 11.1 Dataset and baselines

1,000 labelled prompts across extraction, FAQ, summarization, and tool-selection; **400 tune / 600 held-out**, split before any threshold is chosen. Replay three arms on the same set: (a) strongest eligible endpoint, (b) cheapest eligible endpoint, (c) gateway router. Structured outputs scored by exact checks; prose by a blinded rubric (scorer does not see the arm). The `ai-sre-agent` incident replay (§4.7) is a second, task-real dataset reported alongside, not merged into the 1,000.

### 11.2 Metrics and targets

- **Primary:** cost per successful response (total settled cost including failed attempts ÷ successful responses), per task type and overall. Relative savings always state the denominator (vs strongest-eligible arm).
- **Targets (not results):** ≥ 20% lower spend than the strong baseline with ≤ 2 percentage-point pass-rate drop on held-out data. Missing either target is a reportable result, not a reason to re-split the data.
- **Latency:** TTFT and full latency, p50/p95 where p95 is the `ceil(0.95n)`-th ordered value; gateway overhead measured separately from upstream time.
- **Cache:** uncached and cache-enabled runs reported separately; cache hit rate never blended into routing savings.
- **Uncertainty:** paired comparison across arms (same prompts), with a confidence interval on the pass-rate difference and on cost-per-success; per-task breakdowns so a FAQ win cannot hide an extraction regression.

### 11.3 Quality gates

A policy/endpoint change ships only if held-out pass rate stays within the floor for every task type it serves (floors from `llm-eval-platform`, cited by eval run ID in `quality_floor`). Learned routing (§8.1) and semantic cache (§8.2) each need their own pre-registered gate: beat rules / exact-cache on held-out data by a stated margin, with zero isolation violations, or stay off.

### 11.4 Load and failure tests (simulator)

Local provider simulator: **50 rps for 10 minutes**, target p95 gateway overhead **< 40 ms excluding upstream**. Forced scenarios: provider 429s, 5xx bursts, interrupted streams (pre- and post-first-token), concurrent requests against the final budget unit (§4.4), budget-store outage, price-table change mid-flight. Zero-tolerance assertions: zero cross-tenant cache hits, zero duplicate settlements, zero unapproved (ineligible) fallbacks, zero second completions appended to a stream.

### 11.5 Simulator vs live separation

Simulator results prove gateway behaviour (overhead, ledger, failure handling). Live-provider results prove routing economics. The two are never averaged, never presented in the same table without a column saying which is which, and live runs state provider, model IDs, price-table version, and date.

## 12. Failure modes and recovery

| Failure | Behaviour | Recovery / record |
|---|---|---|
| Provider 429 | Cooldown honouring `Retry-After`; counts toward breaker; one eligible retry pre-stream if budget/deadline allow | Attempt recorded with `outcome=rate_limited`; reservation voided/settled per charge |
| Provider 5xx / timeout pre-stream | One retry on another eligible endpoint within original deadline (§8.4) | Both attempts + both reservations in decision record |
| Mid-stream disconnect | Terminal `interrupted` event; no appended completion (GW-03) | Settle on recorded partial usage; if usage unknown, hold for reconciliation |
| Budget store unavailable | Decline new paid calls `503`; cached eligible responses may still serve if policy allows | No unreserved dispatch, ever; alert on ledger health |
| Price-table drift | Reservations pin price version; settlement uses recorded usage × pinned version; drift vs provider invoice surfaced in reconciliation report | New price version effective-dated; in-flight attempts unaffected |
| Ambiguous usage (dispatched, no usage returned) | Reservation stays `held`, counts against budget | Reconcile from provider usage report or audited operator resolution; never auto-release on a timer alone |
| Redis unavailable | Cache bypassed, health windows reset to conservative defaults, quotas fail closed per policy | Postgres ledger unaffected; eligibility unaffected |
| Policy publish conflict | `409 revision_conflict`; editor re-reads and reapplies | No silent overwrite of another admin's revision |
| Endpoint capability change (context/tools) | `endpoint` row updated; eligibility immediately reflects it | Decision records before/after show the reason-code change |

## 13. Build milestones (solo, part-time)

Assumes a few focused sessions per week alongside a full-time role; each week ends with something demonstrable, not just code.

- **Week 1 — Adapters + ledger skeleton.** FastAPI service, auth/tenant resolution, two endpoint adapters (one real, one simulator), Postgres schema (§9), reservation/settlement transactions, `POST /v1/generate` non-streaming. *Demo:* concurrent final-budget test passes (§4.4).
- **Week 2 — Policy + eligibility + decision records.** Versioned policies, eligibility filter with reason codes, ranking by floor/deadline/cost, `GET /v1/requests/{id}`, exact cache. *Demo:* §4.1–4.3 scenarios as tests.
- **Week 3 — Streaming, quotas, failure handling.** SSE contract (§7.2), circuit breaker, one-retry discipline, Redis quotas/health, simulator failure suite. *Demo:* mid-stream disconnect + 429 storm runs.
- **Week 4 — Admin/ops UI + rollback.** Next.js policy editor with diff, cohort publish, rollback; per-tenant aggregates; request inspector. *Demo:* §4.6 rollback with in-flight pinning.
- **Week 5 — Evaluation harness.** 1,000-prompt set, tune/held-out split, three-arm replay, cost-per-success reporting, load test (50 rps / 10 min). *Demo:* first cost-vs-quality table, simulator and live separated.
- **Week 6 — First client + hardening.** `ai-sre-agent` replay through the gateway; Aegis integration spike (per-node policy name instead of model); docs, threat-model pass, portfolio write-up (§14). Learned-routing experiment only if weeks 1–5 gates are green, and it ships only if it beats rules on held-out data (§8.1).

## 14. Portfolio evidence

What a reviewer should be able to verify without taking claims on faith:

- **Cost-vs-quality table** from §11: three arms, per task type, held-out split, cost per successful response, pass-rate difference with paired uncertainty, denominator stated.
- **Trace of one rejected fallback:** a real decision record where the cheap endpoint was excluded or a fallback was refused (ineligible / budget / post-stream), with reason codes — the differentiated behaviour in §8.6, shown, not asserted.
- **Ledger proof:** the concurrent-budget and duplicate-settlement tests, runnable locally against the simulator.
- **Separate real-provider vs simulator results** (§11.5), with model IDs, price versions, and dates for live runs.
- **Rollback demo:** policy revision published to a cohort and restored, with decision records proving pinning.
- Honest misses: if the 20% / 2-point targets (§11.2) are not met, the table says so and the write-up explains which task type blocked it.

## 15. Risks

- **Quality floors are only as good as the eval set.** A floor from a weak `llm-eval-platform` run routes confidently to a bad endpoint. Mitigation: floors cite eval run + dataset version; per-task gates (§11.3).
- **Price/usage mismatch with providers.** Token counting differences make settled ≠ invoiced. Mitigation: pinned price versions, held ambiguous charges, reconciliation report (§12) — and never claim invoice accuracy.
- **Retry storms under provider degradation.** Mitigation: one retry, original deadline, breaker + cooldowns, retry budget per policy.
- **Cache correctness over cache hit rate.** A wrong hit is worse than a miss. Mitigation: exact-only MVP, eligibility-before-cache, tenant-scoped keys, zero-tolerance isolation tests.
- **Scope creep from siblings.** Aegis, Sourceful, and multi-agent execution each want a feature. Mitigation: §2 non-goals; siblings consume the MVP contract or wait for their gate.
- **Solo maintenance.** Two endpoints and one API in the MVP is a feature: adapter count is the long-term cost driver.

## 16. Open questions

1. Which two endpoints for the MVP — one hosted low-cost + one strong, or is a private/permitted endpoint needed live (not just in the simulator) to make §4.3 credible?
2. Quality-floor source of truth: does `llm-eval-platform` publish floors the gateway imports, or does the gateway own floors and cite eval runs?
3. Budget period and reset semantics per tenant (calendar month vs rolling), and who may approve overage, if anyone?
4. Cache TTL and data-version ownership: who bumps `data_version` for FAQ content, and how does the gateway learn of it?
5. Streaming + idempotency: is replay of a completed stream required, or is returning the stored final record sufficient for MVP clients?
6. Aegis integration shape: per-node policy name, or per-node constraints the gateway turns into a policy? (Affects whether Aegis keeps any model logic.)
7. Learned-router experiment budget: how much held-out data and what margin over rules justify the added opacity, given GW-04 explainability?
