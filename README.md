# Intelligent LLM Gateway & Router

Send a request within a budget: eligibility first (tenant policy, data class, region, context, tools), then the cheapest eligible model clearing the quality floor within the deadline.

## Implemented MVP

- FastAPI `POST /v1/generate` with non-streaming JSON and ordered SSE streaming.
- Server-resolved tenant/authentication, scoped gateway keys, conservative data-class classification, and client hints that can only increase restriction.
- Pre-cache eligibility with per-endpoint reason codes; deterministic quality/deadline/cost routing.
- Tenant-scoped exact cache with policy/data-version binding and eligibility checks before lookup.
- Postgres atomic budget reservations, one settlement per attempt, held ambiguous charges, and idempotency keys.
- One eligible pre-output retry; no retry after visible output or for tool side effects.
- Stored decision records, owner-only inspection, audited single-request operator elevation, and derived tenant aggregates.
- Immutable policy revisions, deterministic cohort selection, optimistic publish conflicts, and rollback with in-flight revision pinning.
- Deterministic local provider simulator with latency, 429/5xx, timeout, missing-usage, and mid-stream failure injection.
- Next.js policy editor, cohort/rollback controls, aggregates, revision diffs, and request inspector.

Learned routing, semantic cache, batch inference, BYOK, and multi-region active-active remain deferred as required by the spec.

## Run with containers

```bash
cp .env.example .env
docker compose up --build
```

Services are exposed on:

| Surface | URL |
|---|---|
| Gateway API | `http://localhost:8000` |
| Provider simulator | `http://localhost:8001` |
| Ops console | `http://localhost:3000` |
| Postgres | `localhost:5433` |
| Redis | `localhost:6379` |

The compose file is intended for local development. Set strong, distinct credentials before using any shared environment. `AUTO_MIGRATE` and `SEED_DEMO_DATA` are explicitly enabled there; disable demo seeds outside development and apply `migrations/001_initial.sql` followed by `migrations/002_separate_replay_bodies.sql` through the deployment migration process. The second migration is idempotent and separates exact replay state from debug inspection state on existing installations.

## Run locally

Requirements: Python 3.12+, Node 20+, Postgres 16+, and Redis for the default quota/cache/health configuration.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
cp .env.example .env
.venv/bin/python -m gateway.bootstrap
.venv/bin/uvicorn gateway.api.main:app --host 127.0.0.1 --port 8000
```

In another shell:

```bash
cd web
npm ci
cp .env.example .env.local
# Set GATEWAY_ADMIN_TOKEN and GATEWAY_OWNER_TOKEN in .env.local.
npm run dev
```

`QUOTA_ENABLED=false` in `.env.example` is only for an isolated machine without Redis. The default is `true`: quota-store failures fail closed. Cache and health failures degrade without weakening eligibility or touching the Postgres ledger.

## API example

```bash
curl -sS -X POST http://localhost:8000/v1/generate \
  -H "Authorization: Bearer $GATEWAY_GENERATE_KEY" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H 'Content-Type: application/json' \
  --data '{
    "policy": "faq-public",
    "input": "How do I reset my password?",
    "max_output_tokens": 250,
    "first_token_ms": 1500,
    "stream": false,
    "data_class_hint": "public"
  }'
```

Use `GET /v1/requests/{id}` with the owning generate key. Admin keys can list/edit policies and read aggregates; single-request operator access requires `X-Operator-Elevation: true` and an audited `X-Operator-Reason`.

| Resource | Purpose |
|---|---|
| `POST /v1/generate` | Route, reserve, dispatch, stream, and settle |
| `GET /v1/requests/{id}` | Read the stored owner/elevated decision record |
| `GET /v1/policies` | List immutable policy revisions |
| `PUT /v1/policies/{name}` | Save a revision with `base_revision` and explicit deployment fields |
| `POST /v1/policies/{name}/rollback` | Restore a revision for new requests |
| `GET /v1/ops/aggregates` | Derive tenant request/cache/latency/spend aggregates |
| `GET /healthz` | Process liveness |

Money is returned as decimal strings, never JSON floats. Prompt/response bodies are not stored by default. Exact idempotency replay bodies are restricted to the replay path; inspector bodies exist only with tenant debug opt-in and are redacted. Both have a configurable TTL (`BODY_LOG_TTL_SECONDS`), and expired copies are purged before replay or inspection. If an identical request is still in flight, replay waits for its terminal record using `IDEMPOTENCY_REPLAY_TIMEOUT_SECONDS` and `IDEMPOTENCY_POLL_INTERVAL_SECONDS` rather than fabricating a failure or dispatching twice. Real ASGI disconnect cleanup is shielded from repeated parent cancellation and bounded by `CANCELLATION_CLEANUP_TIMEOUT_SECONDS` (default 5 seconds); cleanup timeouts are logged.

## Verification

Use a disposable Postgres database for the ledger and HTTP tests; the fixtures drop and recreate only the project tables in that database.

```bash
TEST_DATABASE_URL=postgresql+asyncpg://gateway:gateway@localhost:5432/llm_gateway_test \
  .venv/bin/pytest

cd web
npm run typecheck
npm run build
```

The tests cover concurrent final-unit reservations, exactly-once settlement, held usage, idempotency races, tenant/cache isolation, eligibility before cache, policy changes and rollback, pre-output retry, terminal SSE interruption, validation, redaction, and retention.

## Evidence boundary

Seed prices and quality scores are synthetic simulator fixtures, not live-provider prices or measured model quality. No live-provider credentials or 1,000-prompt labelled dataset are included, so this repository does **not** claim the spec's ≥20% spend reduction, ≤2-point pass-rate drop, 50-rps overhead, or other evaluation targets. Simulator results and future live-provider results must be reported separately with dataset split, denominator, model IDs, price version, and date.

The seed uses a single `monthly` budget row. Calendar reset behavior and overage approval remain explicit deployment decisions from the spec's open questions; do not infer an invoicing system from this ledger.

---
Private portfolio project. Full requirements and deferred-feature gates: `docs/SPEC.md`.
