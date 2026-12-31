# Intelligent LLM Gateway & Router

A policy-driven LLM gateway that selects the cheapest eligible endpoint which satisfies the requested quality floor and first-token deadline. It includes atomic budget accounting, exact-match caching, streaming, immutable routing policies, request inspection, and a Next.js operations console.

> **Status:** functional local MVP backed by a deterministic provider simulator. Postgres, Redis, failure injection, and the operations console are included. Live-provider cost and quality targets have not been evaluated.

## Architecture

```mermaid
sequenceDiagram
    participant C as Client
    participant G as FastAPI gateway
    participant P as Policy and router
    participant R as Redis
    participant D as Postgres
    participant M as Provider adapter

    C->>G: POST /v1/generate
    G->>G: Authenticate, quota, idempotency
    G->>P: Resolve pinned policy and eligibility
    P->>R: Exact-cache lookup after eligibility
    alt Cache hit
        R-->>G: Cached output
        G->>D: Record decision and cache hit
    else Cache miss or bypass
        P->>P: Rank by quality, deadline, and cost
        G->>D: Atomically reserve budget
        G->>M: Dispatch to selected endpoint
        M-->>G: JSON result or ordered SSE chunks
        G->>D: Settle, hold, or void reservation
    end
    G-->>C: Response with correlation ID
```

### Core guarantees

| Area | Behavior |
| --- | --- |
| Authentication | Bearer keys are resolved to server-side tenant, data-class, quota, and scope context. Only SHA-256 key hashes are persisted. |
| Eligibility | Policy, data class, region, context size, tool support, response-schema support, endpoint health, and price are checked before cache lookup or dispatch. |
| Routing | Eligible endpoints are ranked deterministically using task quality floors, remaining first-token budget, estimated cost, and health signals. Every exclusion has a stored reason and phase. |
| Sensitivity | Client data-class hints can increase restriction but can never lower the server-resolved classification. |
| Budget | Postgres reserves the final atomic budget unit before dispatch. Each attempt settles at most once; ambiguous outcomes remain held for reconciliation. |
| Retry | At most one retry of an explicitly retryable pre-output failure is allowed by policy. There is no retry after visible output or for side-effecting tools. |
| Idempotency | Tenant-scoped keys replay the original result. Concurrent callers wait for the original terminal record instead of dispatching twice. |
| Streaming | SSE events have monotonically increasing sequence numbers and explicit `done`, `interrupted`, or `error` terminal types. |
| Policy changes | Revisions are immutable. Cohort assignment is deterministic, writes use optimistic revision checks, and in-flight requests retain their admitted revision. |
| Inspection | The API returns stored decisions, attempts, reservations, and settlements rather than recomputing a route. |

## Quick start with Docker Compose

### Prerequisites

- Docker with Compose v2.
- Ports `3000`, `5433`, `6379`, `8000`, and `8001` available on the host.

### Start the stack

```bash
cp .env.example .env
docker compose up --build
```

Compose starts Postgres 16, Redis 7, the provider simulator, the FastAPI gateway, and the Next.js console. It enables demo seeds, automatic schema creation, and idempotent incremental migrations for local development. `AUTO_MIGRATE` and `SEED_DEMO_DATA` can be overridden through `.env`.

| Surface | Address | Purpose |
| --- | --- | --- |
| Operations console | <http://localhost:3000> | Policies, cohorts, rollback, aggregates, and request inspection |
| Gateway API | <http://localhost:8000> | Generation and operations API |
| Interactive API docs | <http://localhost:8000/docs> | FastAPI Swagger UI |
| OpenAPI schema | <http://localhost:8000/openapi.json> | Machine-readable API contract |
| Provider simulator | <http://localhost:8001> | Deterministic local model endpoint |
| Postgres | `localhost:5433` | Host port for the Compose database |
| Redis | `localhost:6379` | Cache, health, and quota state |

The Compose database is named `llm_gateway`; its internal container port is `5432`. Postgres data persists in the `gateway-postgres` volume.

### Make your first request

In a second terminal, load the development credentials and send a non-streaming request:

```bash
set -a
source .env
set +a

curl -sS -X POST http://localhost:8000/v1/generate \
  -H "Authorization: Bearer ${GATEWAY_GENERATE_KEY}" \
  -H "Idempotency-Key: quickstart-001" \
  -H "Content-Type: application/json" \
  --data '{
    "policy": "faq-public",
    "input": "How do I reset my password?",
    "max_output_tokens": 250,
    "first_token_ms": 1500,
    "stream": false,
    "data_class_hint": "public"
  }'
```

Use a fresh idempotency key for each new logical request. Reusing a key replays the original result rather than dispatching another completion. **Non-streaming requests require a nonblank `Idempotency-Key`; streaming requests accept it optionally. Blank streaming keys are treated as absent, and keys may contain at most 255 characters after trimming.**

A generation response includes:

- `request_id`, `status`, and `correlation_id`.
- The selected `route` and the complete eligibility/ranking `decision`.
- `cache` status and any cache bypass reason.
- `output`, token usage, reserved cost, and settled cost when available.

Monetary values are decimal strings, not JSON floating-point numbers.

For streaming, set `"stream": true` in the same payload and use `curl -N`:

```bash
curl -N -sS -X POST http://localhost:8000/v1/generate \
  -H "Authorization: Bearer ${GATEWAY_GENERATE_KEY}" \
  -H "Idempotency-Key: quickstart-stream-001" \
  -H "Content-Type: application/json" \
  --data '{
    "policy": "faq-public",
    "input": "Explain the gateway in two sentences.",
    "stream": true,
    "data_class_hint": "public"
  }'
```

### Inspect the result

Set `REQUEST_ID` to the ID returned by generation, then use the owning generate key:

```bash
REQUEST_ID='req_replace_me'

curl -sS "http://localhost:8000/v1/requests/${REQUEST_ID}" \
  -H "Authorization: Bearer ${GATEWAY_GENERATE_KEY}"

curl -sS http://localhost:8000/v1/policies \
  -H "Authorization: Bearer ${GATEWAY_ADMIN_KEY}"

curl -sS 'http://localhost:8000/v1/ops/aggregates?period=monthly' \
  -H "Authorization: Bearer ${GATEWAY_ADMIN_KEY}"
```

The quickstart uses the seeded `faq-public` policy. Its synthetic endpoints are `low-cost-a`, `strong-b`, and `private-c`; their prices and quality scores are fixtures, not live-provider data.

## Local development without Docker

### Prerequisites

- Python 3.12 or newer.
- Node.js 20 or newer.
- A Postgres database and role reachable through `DATABASE_URL`.
- Redis for the default quota, cache, and health configuration.

### Gateway

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
cp .env.example .env
# Edit DATABASE_URL, REDIS_URL, GATEWAY_GENERATE_KEY, and GATEWAY_ADMIN_KEY.
set -a; source .env; set +a
.venv/bin/python -m gateway.bootstrap
.venv/bin/uvicorn gateway.api.main:app --host 127.0.0.1 --port 8000 --reload
```

`gateway.bootstrap` explicitly runs startup schema/seed work and shuts down. It is optional when `AUTO_MIGRATE=true` and `SEED_DEMO_DATA=true`, because application startup performs the same idempotent work. Automatic startup creates missing tables and then applies the incremental migrations, so existing tables receive newly added columns too.

The `source` step is required for credential overrides: the seeder reads `GATEWAY_GENERATE_KEY` and `GATEWAY_ADMIN_KEY` directly from `os.environ`. Export them before **every** process that can seed, including `gateway.bootstrap` and `uvicorn` when `SEED_DEMO_DATA=true`. Without that export, the seeder uses its public development defaults even if different values are present in `.env`.

The root `.env.example` sets `QUOTA_ENABLED=false` for an isolated machine without Redis. The application default is `true`; quota-store failures then fail closed. Cache and health failures do not bypass policy eligibility or Postgres accounting.

### Operations console

In another terminal:

```bash
cd web
npm ci
cp .env.example .env.local
# Set GATEWAY_ADMIN_TOKEN and GATEWAY_OWNER_TOKEN from the root .env.
npm run dev
```

Open <http://localhost:3000>.

### Standalone provider simulator

The local gateway uses the in-process simulator by default. To run the simulator as a separate HTTP service:

```bash
.venv/bin/uvicorn simulator.main:app --host 127.0.0.1 --port 8001
```

Set this before starting the gateway:

```bash
export SIMULATOR_BASE_URL=http://127.0.0.1:8001
```

The simulator supports deterministic output, pre-token latency, chunk delays, timeouts, rate limits, 5xx responses, missing usage, and mid-stream disconnects. Scenarios can be supplied through its `POST /v1/endpoints/{endpoint_id}/generate` contract or directly through `SimulatorAdapter` in tests.

## Configuration

Most `Settings` fields are read by Pydantic from process environment variables and the root `.env` file. The two gateway-key exceptions are read directly from `os.environ` by `gateway.services.seed`; exporting them with `set -a; source .env; set +a` is therefore required before local seeding. Compose passes them through the gateway container's `environment:` configuration.

| Variable | Default or development value | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://gateway:gateway@localhost:5432/llm_gateway_dev` | Async Postgres connection |
| `REDIS_URL` | `redis://localhost:6379/0` | Cache, health, and quota connection |
| `REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS` | `1` | Maximum time to establish a Redis connection |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | `1` | Maximum time for a Redis socket read or write |
| `GATEWAY_GENERATE_KEY` | Development-only value in `.env.example` | Generate credential seed; export before seeding rather than relying on `.env` alone |
| `GATEWAY_ADMIN_KEY` | Different development-only value | Admin credential seed; export before seeding and keep distinct from the generate key |
| `SIMULATOR_ENABLED` | `true` | Enables the in-process simulator when no HTTP simulator URL is set |
| `SIMULATOR_BASE_URL` | Unset | Selects the HTTP provider adapter for the standalone simulator |
| `QUOTA_ENABLED` | `true`; `false` in `.env.example` | Enables fail-closed Redis quota enforcement |
| `AUTO_MIGRATE` | `true` | Creates missing tables and applies idempotent incremental migrations at startup; disable for managed deployments |
| `SEED_DEMO_DATA` | `false`; `true` in `.env.example` and Compose | Inserts idempotent local fixtures without resetting budgets or rewriting policies |
| `OPERATOR_ELEVATION_TTL_SECONDS` | `300` | TTL metadata recorded for audited operator elevation |
| `BODY_LOG_TTL_SECONDS` | `86400` | Retention for exact replay and opt-in debug response bodies |
| `IDEMPOTENCY_REPLAY_TIMEOUT_SECONDS` | `30` | Maximum wait for an identical in-flight request |
| `IDEMPOTENCY_POLL_INTERVAL_SECONDS` | `0.01` | Delay between terminal-state checks during replay waits |
| `CANCELLATION_CLEANUP_TIMEOUT_SECONDS` | `5` | Bound for shielded client-disconnect cleanup |

The console uses separate server-only variables: `GATEWAY_BASE_URL`, `GATEWAY_ADMIN_TOKEN`, and `GATEWAY_OWNER_TOKEN`. The owner token is required and must be nonblank for request inspection; the admin token is not a fallback because admin scope alone cannot inspect without audited elevation. Never expose these values with a `NEXT_PUBLIC_` prefix.

## HTTP API

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/generate` | `generate` scope | Validate, route, reserve, dispatch, stream, and settle |
| `GET /v1/requests/{id}` | Owning `generate` key, or audited admin elevation | Read the stored request, tenant, decision, attempts, and usage |
| `GET /v1/policies` | `admin` scope | List immutable policy revisions, creators, and deployment state |
| `PUT /v1/policies/{name}` | `admin` scope | Save a revision or explicitly deploy an existing revision |
| `POST /v1/policies/{name}/rollback` | `admin` scope | Activate an earlier revision for new requests |
| `GET /v1/ops/aggregates` | `generate` for own tenant; `admin` for cross-tenant queries | Derive request, cache, latency, settled-spend, and held-spend aggregates |
| `GET /healthz` | Public | Process liveness only; it is not a dependency-readiness check |

Policy writes accept `document`, `base_revision`, `base_deployment_version`, `cohort_percent`, and `activate_revision`. Saving a document-only draft needs only the document revision check. Deployment changes and rollback require `base_deployment_version`; stale document or deployment tokens return `409 revision_conflict`. Deployment-only activation requires the document to match the existing target revision, and a cohort target must be newer than the current revision. Responses include the resulting `deployment_version`.

Admin scope alone does **not** bypass tenant isolation for request inspection. Cross-tenant operator access requires both headers:

```text
X-Operator-Elevation: true
X-Operator-Reason: support-ticket-123
```

Each elevation is audited and applies to that single inspection. Elevated cross-tenant views never include response bodies, even when the owner tenant enabled debug logging.

### Errors

Errors use a consistent envelope:

```json
{
  "error": {
    "code": "policy_denied",
    "message": "human-readable summary",
    "reasons": []
  },
  "correlation_id": "corr_example"
}
```

Common status meanings include `400` for invalid requests, `401` for authentication failures, `403` for authorization/policy denial, `404` for missing or tenant-isolated records, `409` for revision or in-flight idempotency conflicts, `422` for tool/response-schema validation, `429` for budget exhaustion, and `503` for unavailable dependencies or endpoints. Responses also carry `X-Correlation-ID` and `X-Trace-ID` headers.

### SSE events

| Event | Meaning |
| --- | --- |
| `decision` | Initial request ID, route, cache status, policy revision, and correlation ID |
| `token` | Zero or more ordered output chunks |
| `done` | Successful terminal event with usage and finish reason |
| `interrupted` | Terminal failure after visible output; usage and error code are included when available |
| `error` | Terminal failure before visible output |

Every event payload contains `sequence`. Idempotent stream replays mark the initial decision with `idempotent_replay: true` and reproduce terminal metadata plus the stored output while that replay body is still retained.

## Operations and failure semantics

The console provides policy editing and field-level revision diffs, deterministic cohort publication, rollback, tenant aggregates, and owner-scoped request inspection. Request inspection requires `GATEWAY_OWNER_TOKEN`; the console does not implement audited admin elevation. It is an operator tool, not a substitute for deployment-level authentication; place it behind your SSO, reverse proxy, or other operator authentication.

| Condition | Gateway behavior |
| --- | --- |
| Quota store unavailable | Fails closed when `QUOTA_ENABLED=true`; no provider dispatch |
| Redis call exceeds the remaining deadline | Quota fails closed; cache/health degrade and the deadline prevents dispatch. Finite socket timeouts also bound post-response telemetry and cache writes |
| Cache unavailable | Degrades to bypass/miss after eligibility; policy and ledger guarantees remain intact |
| Budget store unavailable | Refuses the request rather than risking an unaccounted completion |
| Ambiguous provider outcome | Holds the reservation for reconciliation instead of assuming zero cost or retrying blindly |
| Visible stream interrupted | Stores `interrupted`, preserves output/usage metadata, and emits the appropriate terminal event when the client remains connected |
| Client disconnect | Runs probe and ledger cleanup inside a bounded AnyIO shield so repeated ASGI cancellation does not leave the request pending |
| Cleanup deadline exceeded | Logs the cleanup timeout; operators may need to reconcile any request still pending or held |

Response bodies have separate purposes and columns:

- `replay_body` preserves the exact output needed for idempotent replay.
- `response_body` is used only for explicit tenant debug logging and is redacted before storage.
- Expired bodies are purged before replay or inspection according to `BODY_LOG_TTL_SECONDS`.
- The inspector reads stored records; it does not recompute routing decisions. Elevated cross-tenant admin views always omit `output`.

## Project layout

```text
.
├── gateway/
│   ├── api/          # FastAPI routes, schemas, errors, and composition root
│   ├── domain/       # Pure eligibility, classification, and ranking logic
│   ├── providers/    # Provider protocol, simulator, and HTTP adapter
│   ├── services/     # Gateway pipeline, Postgres, ledger, Redis, and events
│   ├── contracts.py  # Shared domain and provider contracts
│   ├── models.py     # SQLAlchemy persistence models
│   ├── security.py   # Bearer authentication and authorization primitives
│   └── config.py     # Environment-backed settings
├── simulator/        # Standalone deterministic provider simulator
├── web/              # Next.js operations console and server-side API proxy
├── migrations/       # Ordered SQL migrations for managed deployments
├── tests/            # Domain, infrastructure, ledger, HTTP, and ASGI tests
├── docs/SPEC.md      # Full requirements and deferred-feature gates
├── compose.yaml      # Local multi-service stack
├── Dockerfile        # Gateway and simulator image
└── pyproject.toml    # Python dependencies and test configuration
```

## Verification

Use a **disposable** Postgres database for the test suite. Fixtures drop and recreate project tables in the configured test database.

```bash
TEST_DATABASE_URL=postgresql+asyncpg://gateway:gateway@localhost:5432/llm_gateway_test \
  .venv/bin/pytest

cd web
npm run typecheck
npm run build
```

Coverage includes:

- Concurrent final-unit budget reservations and exactly-once settlement.
- Held usage, ambiguous disconnects, and cancellation after reservation or settlement commits.
- Idempotency races, exact replay, tenant isolation, and cache invalidation.
- Eligibility before cache, quality/deadline/cost routing, and pre-output retry.
- Policy publication, deterministic cohorts, deployment-version races, optimistic conflicts, and rollback.
- Strict provider usage/SSE validation, probe-owner fencing, and bounded Redis dependencies.
- Ambiguous reserve/settlement commits, post-output holds, post-reservation deadline voiding, and settlement-conflict usage preservation.
- Tool/JSON Schema validation, sensitivity classification, redaction, elevated-inspection privacy, and retention.
- Ordered SSE interruption and real ASGI 2.3 `http.disconnect` regressions during admission and after visible tokens, with shielded cleanup.

Tests use the deterministic simulator and explicit fault injection; no live-provider credentials are required. Postgres is required for the ledger and HTTP integration tests.

## Deployment notes

1. Replace all development credentials with distinct, high-entropy values and protect them with your secret manager.
2. Disable `SEED_DEMO_DATA` outside local development.
3. Disable `AUTO_MIGRATE` when using a managed migration process. Apply `migrations/001_initial.sql`, `migrations/002_separate_replay_bodies.sql`, then `migrations/003_policy_deployment_version.sql` in order. The second migration also upgrades columns added to early `001` schemas, records a marker, and preserves existing split replay/debug bodies on reruns; the third adds the policy deployment concurrency version. The gateway image includes these scripts, and automatic startup applies the incremental scripts after creating missing tables.
4. Restrict network access to Postgres and Redis, terminate TLS at the public edge, and put the operations console behind operator authentication.
5. Add separate dependency-readiness checks; `/healthz` only reports process liveness.
6. Decide calendar budget-reset and overage-approval behavior for your deployment. The seed contains a single `monthly` budget row and is not an invoicing system.

## Current scope and evidence boundary

Deferred features include learned routing, semantic cache, batch inference, BYOK, and multi-region active-active deployment.

Seed prices and quality scores are synthetic simulator fixtures. This repository does not include live-provider credentials or the specified 1,000-prompt labelled evaluation dataset, so it does **not** claim the specification's targets of at least 20% spend reduction, at most a 2-point pass-rate drop, or 50-rps overhead.

Future simulator and live-provider evaluations should be reported separately with the dataset split, denominator, model IDs, price version, evaluation date, and raw results.

Full requirements and acceptance gates: [`docs/SPEC.md`](docs/SPEC.md).
