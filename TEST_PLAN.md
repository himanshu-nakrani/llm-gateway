# LLM Gateway — Comprehensive Test Plan

## 1. Scope and baseline

- **Baseline reviewed:** `f7bae4d2f9` (`main`, clean and synchronized with `origin/main`).
- **Goal:** close the highest-risk P0/P1 gaps without changing production behavior or weakening existing tests.
- **Existing suite:** 241 pytest tests collected. The first full baseline run finished with **240 passed, 1 failed** in 91.33s. The failed existing test, `tests/test_verification_followup.py::test_elevated_inspection_withholds_logged_output`, passed alone and when its whole file was rerun (21 passed), so it is an order/timing-sensitive baseline flake, not yet a confirmed product defect.
- **Coverage baseline:** measured before adding new tests. All 241 existing tests passed under coverage in 84.44s. Backend coverage is **87.01% line (3095/3557)**, **67.97% branch (643/946)**, and **83.01% combined**. Frontend has no executable tests and measures **0% statement/line coverage**; its branch/function baseline is not meaningful until tests execute the modules.
- **Production code:** no production changes are planned. A confirmed product bug will be retained as a failing expectation marked `xfail` with a reason and an issue note here, not silently fixed.
- **Existing tests:** no deletion, weakening, or rewrite is planned. Any necessary test-only correction will be listed explicitly in §12.

## 2. Phase 1 — Repository map

### 2.1 Languages, frameworks, and entry points

| Area | Stack and entry points | Module boundary |
| --- | --- | --- |
| Gateway | Python 3.12, FastAPI, Pydantic 2, Uvicorn | `gateway.api.main:app`; `create_app()` also supports isolated ASGI tests |
| CLI/startup | `python -m gateway.bootstrap`; container Uvicorn commands | Builds the same runtime, runs startup, then shutdown |
| Domain | Pure Python dataclasses and Pydantic contracts | `gateway/contracts.py`, `gateway/domain/{classification,routing,cache}.py` |
| Persistence | SQLAlchemy 2 async, asyncpg, Postgres 16 | `gateway/models.py`, `gateway/db.py`, `gateway/services/{postgres,ledger,seed}.py` |
| Cache/health/quota | redis-py async and Lua | `gateway/services/{cache,health,quota}.py` |
| Providers | Common `ProviderAdapter` protocol; in-process simulator and thin HTTP adapter | `gateway/providers/{simulator,http}.py` |
| Simulator HTTP | FastAPI, JSON and SSE | `simulator.main:app`; `POST /v1/endpoints/{endpoint_id}/generate` |
| Operations console | Next.js 15 App Router, React 19, strict TypeScript | Server page/route handlers, client components, shared pure helpers |
| Deployment | Docker, Compose, Postgres volume, environment configuration | `Dockerfile`, `web/Dockerfile`, `compose.yaml`, `.env.example` |
| Migrations | SQL/PLpgSQL plus a raw-asyncpg incremental runner | `migrations/001…003`, `gateway/migrate.py` |

There are no separate queue workers or cron processes. Background behavior is request-scoped async streaming/cancellation and lifespan startup/shutdown. Postgres is the system of record; Redis is disposable cache/health/quota state, never the money ledger.

### 2.2 Public HTTP and console surfaces

| Surface | Auth/permission | Primary risks |
| --- | --- | --- |
| `GET /healthz` | Public liveness only | Must not imply DB/Redis/provider readiness |
| `POST /v1/generate` | `generate` scope | Validation, idempotency, eligibility, cache isolation, budget atomicity, retry, SSE/cancellation |
| `GET /v1/requests/{id}` | Owner tenant or audited admin elevation | Cross-tenant disclosure, output privacy, audit integrity |
| `GET /v1/policies` | `admin` | Revision/deployment metadata and permission denial |
| `PUT /v1/policies/{name}` | `admin` | Immutable documents, cohort/activation checks, optimistic concurrency |
| `POST /v1/policies/{name}/rollback` | `admin` | Current-revision checks, rollback targeting, audit trail |
| `GET /v1/ops/aggregates` | Admin all/filtered; owner forced to own tenant | Tenant isolation, period validation, aggregate correctness |
| `/docs`, `/redoc`, `/openapi.json` | Framework defaults | Published contract; deployment exposure is an operational decision |
| Next `/` | Server-rendered initial data | Independent partial failures and truthful empty/error states |
| Next `/api/policies`, `/api/aggregates` | Server-held admin credential | Credential selection, proxy errors, no browser secret leakage |
| Next `/api/requests/[id]` | Server-held owner credential | No admin fallback, encoded IDs, owner-only inspection |
| Next policy mutation routes | Server-held admin credential | JSON guards, encoded names, exact mutation forwarding |

### 2.3 External integrations and configuration

- **Postgres:** tenants/keys, policies/prices, requests/attempts/reservations, outbox/audit, budgets and aggregates. Tests use only a disposable local database through `TEST_DATABASE_URL`; fixtures drop/recreate project tables and must never point at development or production data.
- **Redis:** exact cache, rolling health/circuit breakers, half-open probe ownership, and fixed-window quota. Unit tests use the repository's fakes. No external Redis service will be contacted.
- **Providers:** deterministic in-process simulator, simulator ASGI transport, and `httpx.MockTransport`. No live provider credentials or paid APIs.
- **Filesystem:** `.env` is read from the process working directory; migration SQL is resolved relative to `gateway/migrate.py`; frontend environment is server-only.
- **Environment:** database/Redis URLs and timeouts, replay/body/operator TTLs, quota/migration/seed switches, simulator selection, and distinct generate/admin seed keys. Seed keys are read directly from `os.environ`, unlike Pydantic settings.
- **Browser/server boundary:** browser code calls same-origin Next routes; only Next server code holds gateway tokens and calls the gateway with a 10-second timeout, `no-store`, and `redirect: "error"`.

## 3. Existing tests, conventions, and critical paths

### 3.1 Current tooling and conventions

- `pyproject.toml` configures pytest with `testpaths = ["tests"]`, `asyncio_mode = "auto"`, and quiet output.
- Test extras currently contain pytest, pytest-asyncio, and aiosqlite. No global `conftest.py`; factories/fakes are local to test modules and some suites import helpers from `test_api.py`.
- Postgres-backed suites use real row locks/MVCC and disposable schemas. SQLite is not an acceptable substitute for those concurrency proofs.
- Provider tests use in-process adapters, ASGI transport, and mock HTTP transport. Redis tests use explicit fake clocks and fake Redis objects.
- Existing tests use descriptive behavior names, arrange-act-assert sections, parametrization, and direct state/output assertions. New tests will follow that style.
- Frontend has only `typecheck` and `build`; there are no executable TS/React tests, frontend coverage, or CI configuration.
- Ruff, coverage.py, and random-order pytest support are not installed.

### 3.2 Existing strengths to preserve

- Idempotent replay, owner isolation, same-body concurrent replay, cache invalidation, and pre/post-output retry behavior.
- Exact-once settlement/void, final-unit reservation races, held ambiguous usage, and conflicting settlement terms.
- Real ASGI 2.3 disconnects during admission and after output, shielded cleanup, and provider iterator closure.
- Provider malformed usage/SSE/text handling, cache tenant scoping and malformed-entry misses, health-owner fencing, and migration column/body upgrades.
- Policy deployment versions, stale-writer exclusion, owner/elevated inspection privacy, and seed credential validation.

### 3.3 Critical paths prioritized for new tests

1. Authentication/key lifecycle and scope/tenant permission boundaries.
2. Decimal conservation and database-enforced immutable/append-only records.
3. Conflicting-body idempotency races and persistence failure windows around reserve/settlement.
4. Provider timeout/metadata classification before money or health side effects.
5. Aggregates authorization and correctness; this endpoint currently has no direct test.
6. Frontend policy mutation safety and server credential/proxy boundaries; these recently changed and previously had no executable tests.

## 4. Priorities and test types

- **P0 critical:** could cause cross-tenant disclosure, duplicate/incorrect charging, budget corruption, immutable-record mutation, unsafe policy cutover, or duplicate provider dispatch.
- **P1 important:** could produce misleading operations data, violate API/UI contracts, strand resources, or make failure behavior nondeterministic.
- **P2 nice-to-have:** broader aesthetic/browser/performance coverage with lower immediate correctness risk.

Test types used below:

- **Unit:** pure domain, validation, formatting, normalization, and small state machines.
- **Integration:** real disposable Postgres, ASGI transport, and repository fakes at external boundaries.
- **Contract:** HTTP/JSON/SSE/provider/Next proxy request and response compatibility.
- **Component:** React Testing Library interaction tests with mocked API boundaries.
- **Property-based:** deterministic seeded/permutation invariants using the standard library; no new property framework is required.
- **E2E:** reserved for a later real-browser suite; not added in this increment.

## 5. Module/surface test matrix

| Module/surface | What to test | Type | Priority | Risk covered |
| --- | --- | --- | --- | --- |
| `gateway/contracts.py` | Exact numeric limits, wrong JSON types, null/bool/fractional values, tool count/name/schema limits, UTF-8 size boundaries, extra fields | Unit + HTTP contract | P0/P1 | Budget/deadline manipulation, ambiguous validation, oversized input |
| `gateway/security.py` + authenticator | Missing/malformed/unknown/disabled/expired keys, inactive tenants, future-expiry control, scope requirements | Unit + Postgres integration + HTTP contract | P0 | Authentication bypass and revoked-access use |
| `gateway/api/routes.py` | Scope matrix, idempotency header length/Unicode whitespace, elevation reason validation, aggregate query boundaries | ASGI contract | P0/P1 | Permission bypass, driver-dependent 500s, confusing errors |
| `GatewayService.aggregates` | Owner forcing, cross-tenant 404, admin all/filtered, monthly/all periods, empty rows, spend/cache/latency aggregation | Postgres integration | P0/P1 | Tenant data leakage and misleading operations metrics |
| `gateway/domain/routing.py` | Invalid/NaN/infinite facts, price mismatch/version, deterministic ties, input permutations, decimal cost boundaries | Unit + seeded property | P0/P1 | Nondeterministic or unsafe route selection |
| `gateway/domain/cache.py` | Every endpoint identity field, ordering canonicalization, tenant/scope/policy/request binding, large/unicode input | Unit + seeded property | P0 | Stale/model-mismatched or cross-tenant cache hits |
| `gateway/services/cache.py` | Same physical key with wrong embedded tenant, scoped-write mismatch without mutation, corrupt UTF-8/JSON/types | Unit/integration fake | P0 | Cross-tenant cache disclosure |
| `gateway/services/ledger.py` | Sub-quantum rounding, returned-vs-reloaded Decimal values, conservation after reserve/settle/void, invalid token/amount types | Postgres integration | P0 | Silent money creation/loss and inconsistent API receipts |
| `GatewayService` persistence windows | Failure after reserve before dispatch; failure after settlement before attempt/outbox update; replay consistency | Postgres fault injection | P0 | Stranded holds and contradictory request/attempt/ledger state |
| Idempotency insertion | Different bodies racing on one tenant/key; same key across tenants; replay winner consistency | Postgres concurrency | P0 | Duplicate dispatch or wrong-body replay |
| `gateway/providers/http.py` | Read timeout vs lost response, provider request ID type/length, error code/message/retry-after types, no adapter retry | Mock-transport contract | P0/P1 | Ambiguous retry, late DB errors, invalid health/money metadata |
| `gateway/api/deps.py`, `bootstrap.py`, `main.py` | Startup failure cleanup, close failure continuation, no-provider construction, liveness isolation | Unit/fake integration | P1 | Leaked clients/engines and masked root errors |
| `migrations/*` + startup | Fresh-schema trigger presence/enforcement, baseline upgrade chain, concurrent/rerun appliers | Postgres integration | P0/P1 | ORM-only startup silently omitting integrity triggers |
| `gateway/services/quota.py` / `health.py` | Existing fake-boundary edges; actual Redis Lua/window race only if a local disposable Redis is supplied | Unit now; integration follow-up | P1/P2 | Quota reset and stale probe admission |
| `web/lib/format.ts` | Large decimals beyond JS safe integer, signs, grouping, `.5`, trailing zeros, invalid/missing values, nonfinite numbers, UTC/invalid dates | Unit | P1 | Misleading money/time display |
| `web/lib/normalize.ts` | Actual API envelopes, nested aliases, defaults, grouping/sorting, malformed/unusable payloads, raw request identity | Unit/contract | P1 | Incorrect operations evidence and UI crashes |
| `web/lib/api-client.ts` | URL encoding, headers, network/body-read failures, malformed JSON, backend error/correlation propagation | Unit contract with mocked fetch | P1 | Wrong mutation target and misleading errors |
| `web/lib/gateway-server.ts` + Next routes | Admin vs owner credentials, blank owner no fallback, URL protocol, timeout/redirect/malformed response, route JSON guards | Node contract with mocked fetch/modules | P0/P1 | Credential leakage and unsafe proxy behavior |
| `PolicyEditor.tsx` | Save/publish/rollback payloads, 100% confirmation, Cancel/Confirm exactly once, stale target no mutation | Component | P0 | Accidental cutover/rollback and duplicate mutations |
| `PoliciesPanel.tsx` | Receipt survives keyed remount, returned revision selection, stale receipt clearing, refresh failure feedback | Component | P0/P1 | Wrong revision edited and lost audit feedback |
| `RequestInspector.tsx` | Trimmed ID, blank disabled, loading/error/success, Clear resets all state, stored evidence rendering | Component | P1 | Wrong-record inspection and stale sensitive data |
| `AggregatesPanel.tsx` / `Console.tsx` / `page.tsx` | Independent initial failures, loading/error/empty distinctions, overview calculations, accessible names | Component/server contract | P1 | Misleading metrics and unavailable workflows |
| `PolicyDiff.tsx` | Nested/array changes, identical/single revision states, selector coherence, accessible region names | Component | P1 | Misleading policy comparison |

## 6. Edge-case matrix

| Edge class | Planned examples |
| --- | --- |
| Empty/null | Missing bearer, blank idempotency/elevation reason, null optional provider usage, empty aggregates/policies, missing request ID, empty cache collections |
| Boundary | Output tokens 1/32,768 and adjacent values; first-token 1/120,000 ms; temperature 0/2; 32/33 tools; idempotency 255/256 trimmed characters; trace 64/65 already covered; money at 18 fractional digits and half quanta |
| Invalid types | Booleans as integers, numeric strings, fractional counts, arrays/null at object roots, wrong boolean/string fields, malformed provider metadata and cache containers |
| Large inputs | Input/schema byte limits and one byte over, large Decimal coefficients, large grouping values, overlong policy/path/provider identifiers |
| Unicode | Multibyte and astral input, composed vs decomposed idempotency bodies, Unicode whitespace, raw UTF-8 vs escaped JSON size, encoded console path segments |
| Time/timezone | UTC date rendering, invalid dates, fixed fake clocks, exact cache/quota expiry, monthly/all aggregate periods, operator/body TTL boundaries |
| Retries | Pre-first-token timeout may retry once; post-output and side-effecting tools never retry; adapters never retry internally; conflicting idempotent terms never dispatch twice |
| Timeoutes | Connect/read/response-body timeouts, remaining-deadline expiry, replay timeout, post-success dependency hangs, finite Redis socket configuration |
| Partial failures | Reserve succeeds then attempt/outbox write fails; settlement succeeds then attempt/outbox write fails; cache/health fails after paid success; one initial console fetch fails while the other succeeds |
| Races | Final budget unit, identical/conflicting idempotency bodies, policy deployment writers, half-open probe owners, migration rerun/appliers, price update during flight |
| Permissions | Generate vs admin scope, owner vs cross-tenant inspection/aggregates, elevated reason/audit, blank owner credential never falls back to admin |

## 7. Planned new test organization

### 7.1 Backend (pytest)

- `tests/test_http_contract_boundaries.py` — fast ASGI validation, header, scope, and elevation contracts.
- `tests/test_auth_aggregates.py` — disposable-Postgres key lifecycle and aggregate authorization/correctness.
- `tests/test_routing_properties.py` — deterministic permutation/property invariants and invalid routing facts.
- `tests/test_cache_isolation_followup.py` — same-key tenant mismatch and remaining endpoint identity fields.
- `tests/test_money_precision.py` — Decimal rounding/conservation and returned/reloaded consistency.
- `tests/test_idempotency_races.py` — conflicting-body and cross-tenant key races.
- `tests/test_persistence_faults.py` — post-reserve/post-settlement failure windows.
- `tests/test_provider_contract_boundaries.py` — timeout and malformed metadata contracts.
- `tests/test_runtime_lifecycle.py` — startup/shutdown failure cleanup with fakes.
- `tests/test_startup_integrity.py` — fresh-schema SQL trigger enforcement and migration chain.

Shared builders will be added only when at least two new modules benefit. Existing `test_api.make_harness`, `test_domain` builders, and infrastructure fakes will be reused rather than duplicated.

### 7.2 Frontend (Vitest)

- `web/lib/{format,normalize,errors,api-client}.test.ts` — pure/helper and mocked-fetch contracts.
- `web/lib/gateway-server.test.ts` and colocated Next route tests — server-only credential/proxy contracts.
- `web/components/{PolicyEditor,PoliciesPanel}.test.tsx` — P0 mutation and receipt workflows.
- `web/components/{RequestInspector,AggregatesPanel,PolicyDiff}.test.tsx` and `web/app/page.test.tsx` — P1 rendering/workflow contracts.
- `web/test/factories.ts` — explicit valid policy/revision/aggregate/request builders; `web/test/setup.ts` only for shared cleanup.

## 8. Tooling and dependency justification

No production dependency will be added.

### Python test extras

- **`coverage[toml]`**: required for the requested line **and branch** coverage before/after reports; the standard library cannot provide equivalent branch reporting.
- **`ruff`**: the repository already declares Ruff line length/target but has no installed linter; needed for the requested lint/format verification.

No Hypothesis dependency: deterministic seeded standard-library property loops are sufficient for the planned routing/fingerprint invariants. No random-order plugin is added solely for this task; random order is currently unsupported, so repeated explicit/reverse-order runs will be reported instead.

### Frontend development dependencies

- **`vitest`**: minimal TS/TSX runner compatible with the existing strict TypeScript/module setup.
- **`jsdom` + `@testing-library/react` + `@testing-library/user-event`**: required for the P0 React mutation/confirmation workflows; pure Node tests cannot exercise these behaviors.
- **`@vitest/coverage-v8`**: required for frontend line/branch coverage delta.

Playwright is deliberately not added in this increment: real keyboard/layout E2E is P2 and would add a heavy browser runner. No snapshot library is added.

## 9. Verification and coverage method

1. Install only the justified test/dev tools and record the **before** suite/coverage result before creating test files.
2. Add P0 tests first, then P1. Run each new file during development and the complete suite after integration.
3. Backend: `coverage run --branch -m pytest`, followed by per-module `coverage report`/`coverage json`; frontend: `vitest run --coverage` with V8 line/branch reports.
4. Run every new test file at least twice. Repeat in reverse/explicit order because no random-order plugin is installed. Use event barriers/fake clocks, never sleeps.
5. Run Ruff check/format checks on new/changed Python tests and TypeScript typecheck plus the frontend production build.
6. Record any test over ~1s and why. Real-Postgres concurrency/migration tests are expected to exceed 1s because they require real locks and schema setup; pure unit/component tests should remain below that threshold.
7. Update this plan with exact before/after line/branch coverage, test counts by type/priority, slow tests, known xfails, and remaining risks.

### Commands

```bash
# Python, using only a disposable database
python -m pip install -e '.[test]'
TEST_DATABASE_URL='postgresql+asyncpg://user:pass@localhost:5432/disposable' pytest
TEST_DATABASE_URL='postgresql+asyncpg://user:pass@localhost:5432/disposable' coverage run --branch -m pytest
coverage report -m

# Frontend
cd web
npm ci
npm run typecheck
npm test
npm run build
```

## 10. Deliberate exclusions and P2 follow-ups

- No live third-party LLM calls, paid credentials, production data, or invoice-accuracy claims.
- No external Redis service in this environment. Actual Redis Lua quota-window and health-probe races remain P2 unless a disposable local Redis/testcontainer is supplied.
- No Docker/testcontainer dependency: Docker is unavailable in the current environment. Existing local disposable Postgres remains the integration boundary.
- No Playwright/Cypress browser farm, visual snapshots, pixel-perfect CSS assertions, load/performance benchmarks, or chaos testing of real networks.
- No exhaustive fuzzing of every SQLAlchemy model or every CSS breakpoint; P0/P1 behavior is prioritized over shallow coverage.
- No live-provider price/quality evaluation and no multi-region failover test.
- P2 follow-ups: actual Redis Lua races, real keyboard/scroll/reduced-motion E2E, price-change-during-flight integration, concurrent migration appliers, large-payload performance, and full simulator HTTP failure-matrix expansion.

## 11. Bugs and suspicious behavior log

### Confirmed test/baseline issues

- **TEST-B001 — order/timing-sensitive existing test:** the first 241-test baseline run had one failure in `test_elevated_inspection_withholds_logged_output` (`KeyError: request_id`); the test passed alone and its file passed 21/21 on rerun. Root cause is not yet established. No production change will be made without a deterministic reproduction. Any existing-test synchronization correction must be explicitly logged in §12.
- **TEST-B002 — inconsistent Postgres skip behavior:** only some suites declare the module-level `TEST_DATABASE_URL` skip. Running `tests/test_asgi_disconnect.py::test_asgi_23_disconnect_during_admission_after_headers` without the variable reproduced an `AssertionError` at `tests/test_api.py:85` instead of a clean skip. This is a test-runner usability issue, not a production bug. The documented disposable-database requirement remains mandatory.

### Confirmed product bugs retained as strict xfails

No production code was changed for these findings.

- **PRODUCT-001 — pre-dispatch persistence failures strand unused budget.** `tests/test_persistence_faults.py::test_pre_dispatch_persistence_failure_releases_unused_hold` fails for both the `dispatched` attempt write and `attempt.reserved` outbox append. Actual: zero provider calls, reservation `held`, attempt `reserved`/`dispatched`, and available budget reduced by the reserve amount. Required: no provider work means the unused hold is voided and the budget restored. Both cases are strict xfails. The file took 14.49s for four cases because each uses real Postgres schema setup and transactions.
- **PRODUCT-002 — post-settlement persistence failures contradict committed usage.** `tests/test_persistence_faults.py::test_post_settlement_persistence_failure_preserves_committed_usage` fails for both the terminal attempt write and `attempt.completed` outbox append. Actual: reservation is `settled` and token usage exists, but attempt remains `dispatched` or request becomes `failed`. Required: settled usage and terminal request/attempt state must remain consistent. Both cases are strict xfails and use real Postgres, so they exceed 1s.
- **PRODUCT-003 — fresh automatic startup omits SQL integrity triggers.** `tests/test_startup_integrity.py` proves the managed `001_initial.sql` control installs all four triggers, but fresh `RuntimeResources.startup()` allows direct SQL rewriting of policy documents, outbox events, and audit events (`DID NOT RAISE`). The three fresh-start cases are strict xfails. The managed control passes. The file took 9.54s for four cases because each resets and migrates a real disposable schema.

- **PRODUCT-004 — nonpositive price versions are selectable.** `tests/test_routing_properties.py::test_nonpositive_price_version_fails_closed_before_selection` independently fails for versions 0 and -1: the invalid cheap endpoint wins instead of the healthy control. The ledger rejects these versions only later, after routing has selected them. Both cases are strict xfails.
- **PRODUCT-005 — malformed retry-after facts can bypass fail-closed routing.** `tests/test_routing_properties.py::test_invalid_retry_after_fact_fails_closed_before_selection` independently fails for -1, NaN, and negative infinity; the malformed cheap endpoint wins. Positive infinity remains an unmarked passing cooldown control. Only the three failing parameters are strict xfails.
- **PRODUCT-006 — half-quantum Decimal rounding breaks conservation and receipts.** Both tests in `tests/test_money_precision.py` independently fail. Reserve of `1.5e-18` returns `1.5e-18` but reloads as `2e-18`; settlement of `5e-19` returns `5e-19` but reloads as `1e-18`. In both cases available + held/settled is `1.000000000000000001` against a `1.000000000000000000` limit. Both cases are strict xfails. The exact-18-digit control and all 20 invalid-input cases pass; both idempotency race tests also pass.

- **PRODUCT-007 — failed inspection has no Clear action.** `web/components/RequestInspector.test.tsx` independently reproduced that an error leaves the ID and alert in place with no Clear button because Clear is rendered only for a loaded record. The case is marked with Vitest `it.fails` (strict expected failure); the other six inspector tests pass.
- **PRODUCT-008 — invalid provider request IDs reach success persistence.** Integer, boolean, and 257-character IDs are accepted by `HTTPProviderAdapter`, and the service-level overlong ID reaches settlement/health instead of raising `invalid_provider_response`. Four cases are strict xfails; absent and 256-character controls pass.
- **PRODUCT-009 — malformed provider error metadata is accepted.** Boolean, fractional, and negative `retry_after_ms` values are accepted on generate and SSE paths; empty code/message values are accepted; the service persists `provider_unavailable` instead of `invalid_provider_response`. Only the reproduced parameters are strict xfails. Numeric-string retry-after is separately skipped as `CONTRACT-DECISION` because compatibility is unspecified; valid zero/positive integers and null/integer code/message controls remain unmarked.
- **PRODUCT-010 — runtime failure paths leak or skip cleanup.** Eleven cases in `tests/test_runtime_lifecycle.py` are strict xfails: migration/seed/purge startup failure through public lifespan, bootstrap startup failure, provider/Redis close failure, combined cleanup failures, and no-provider construction. Actual cleanup counts are zero for resources that should be closed exactly once. Successful shutdown and engine-disposal-error controls pass.
- **PRODUCT-011 — wrong JSON types are silently coerced.** Ten cases in `tests/test_http_contract_boundaries.py` are strict xfails: booleans/numeric strings for output tokens, first-token deadline, stream, temperature, and seed reach the service instead of receiving structured 400. Fractional, null, and other wrong-type controls are rejected and remain unmarked.
- **PRODUCT-012 — whitespace-only operator elevation reasons are accepted.** Three cases are strict xfails because the route forwards space/tab-only reasons instead of returning structured 400.
- **PRODUCT-013 — blank aggregate tenant IDs are accepted.** Empty and space-only tenant filters return 200 with an empty aggregate list and reach persistence instead of structured 400. Only those two parameters are strict xfails; the 129-character rejection and 128-character boundary controls pass.

- **PRODUCT-014 — stale rollback selection is silently replaced.** `web/components/PolicyEditor.test.tsx` independently reproduces a selected r2 becoming current and the UI silently substituting r1 instead of rejecting the stale selection. The case is marked `it.fails`; no mutation should be sent.
- **PRODUCT-015 — an invalidated rollback confirmation still mutates.** After confirmation for current r3 → target r2, rerendering with r2 current and clicking Confirm sends `activate_revision=2, base_revision=2`. The case is marked `it.fails`; confirmation must revalidate the target and send nothing when it becomes invalid.

### Product-bug candidates to reproduce (not yet confirmed)

These remain code-derived hypotheses, not findings yet. A new test will be marked `xfail` and moved into the confirmed section only if it deterministically demonstrates a contract violation:

1. Overlong policy names may become driver-dependent 500 responses instead of deliberate 4xx contracts.
2. Post-success cache/health awaits and nonpositive timeout settings may produce unbounded or tight-loop behavior.
3. Compose may omit documented tuning overrides.
4. Numeric-string `retry_after_ms` compatibility needs an explicit provider-contract decision; its test is skipped as `CONTRACT-DECISION`, not called a product bug.

## 12. Existing-test and test-generation change log

### Pre-existing tests

Two test-only flake corrections were required after repeated full runs, and are explicitly flagged here:

- `tests/test_api.py::body` now defaults non-deadline requests to `first_token_ms=30_000` instead of 1500. Repeated normal and coverage runs showed real-Postgres admission occasionally exceeding 1.5s, causing unrelated tests to fail with deadline 503s. Deadline-specific tests retain explicit small budgets (`1`, `1000`, etc.), so their behavior is not weakened.
- `tests/test_resource_lifecycle_followup.py::test_disconnect_closes_provider_iterator` now awaits `provider.closed` with `asyncio.wait_for(..., timeout=5)` instead of immediately asserting the event after the ASGI driver returns. This removes a cleanup race without using sleeps or changing the required close behavior.

No pre-existing test was deleted or had its intended behavioral assertion weakened. Ruff has only formatted new files.

### Corrections to newly generated tests before product classification

- Parallel-generation database URLs were replaced with a guarded `llm_gateway_test*` disposable-name check so the complete suite can run with one ordinary `TEST_DATABASE_URL`; the isolated generation databases remain supported.
- Pre-first-token `ReadTimeout` expectations were corrected to retryable, matching `docs/SPEC.md` §8.4; lost responses remain non-retryable. No product xfail was assigned for the original incorrect expectation.
- Runtime cleanup tests were moved from direct `RuntimeResources.startup()` calls to the public lifespan/bootstrap ownership boundaries.
- Three raw-UTF-8 Unicode-header cases were skipped as `TEST-BOUNDARY`: those bytes do not deliver the intended Unicode whitespace through ASGI's latin-1 header boundary.
- Denied elevation now prohibits record/audit access while allowing routine expired-body purging; the original zero-store-call assertion was overbroad.
- Numeric-string `retry_after_ms` is skipped as `CONTRACT-DECISION`, not asserted as either valid or a product defect.
- A new permutation helper's loop closure was extracted and typed; Ruff then formatted the new files. No behavioral assertion was weakened.

## 13. Final results

### Test inventory

Priority and type are separate classifications; the tables are not cross-tabulated. Parametrized cases are counted individually. Two service-level provider cases are counted as integration, and the async server page tests as contract tests.

| Priority | Backend | Frontend | Total |
| --- | ---: | ---: | ---: |
| P0 critical | 130 | 42 | 172 |
| P1 important | 85 | 115 | 200 |
| **Total** | **215** | **157** | **372** |

| Type | Backend | Frontend | Total |
| --- | ---: | ---: | ---: |
| Unit / deterministic property | 52 | 64 | 116 |
| Integration (disposable Postgres/SQLite and service fakes) | 52 | 0 | 52 |
| HTTP/provider/proxy contract | 111 | 62 | 173 |
| React component | 0 | 31 | 31 |
| Real-browser E2E | 0 | 0 | 0 |
| **Total** | **215** | **157** | **372** |

No production source file was changed. Tooling changes are limited to test extras, frontend dev dependencies/scripts, Vitest configuration, ignore rules, and this plan.

### Full-suite and repeat results

| Run | Result |
| --- | --- |
| Complete backend suite | **394 passed, 5 skipped, 57 xfailed** in 118.46s (456 cases) |
| Complete backend suite under branch coverage | **394 passed, 5 skipped, 57 xfailed** in 111.97s |
| New backend cases in reverse file order | **153 passed, 5 skipped, 57 xfailed** in 43.65s (215 cases) |
| Complete frontend suite | **157 passed** in 59.80s (16 files) |
| Complete frontend suite with V8 coverage | **157 passed** in 55.70s |
| Frontend suite in reverse file order | **157 passed** in 53.69s |
| Frontend typecheck and production build | **Passed** |

There are **60 strictly expected product-failure cases**: 57 backend `xfail` cases and 3 frontend `it.fails` cases, covering PRODUCT-001 through PRODUCT-015 in §11. There are **5 documented skips**: two numeric-string `retry_after_ms` cases awaiting `CONTRACT-DECISION`, and three invalid raw-UTF-8 header transport cases marked `TEST-BOUNDARY`. No unexpected failure remains in the final runs.

Random-order plugin support is not installed, so no random-order claim is made. Every new backend and frontend file was run in normal and reverse order; the complete backend suite also passed twice after the final test-fixture corrections. No sleeps were added; synchronization uses events, barriers, fake clocks, and bounded waits.

### Coverage delta — backend

Coverage.py JSON metrics are used for exact line and branch percentages. **Total line coverage increased from 87.01% to 89.26% (+2.25 percentage points), branch coverage from 67.97% to 71.67% (+3.70 pp), and combined coverage from 83.01% to 85.57% (+2.55 pp).**

| Module | Line before | Line after | Δ pp | Branch before | Branch after | Δ pp |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `gateway/__init__.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/api/__init__.py` | — | — | — | — | — | — |
| `gateway/api/deps.py` | 96.49% | 98.25% | +1.75 | 50.00% | 66.67% | +16.67 |
| `gateway/api/errors.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/api/main.py` | 80.00% | 85.56% | +5.56 | 50.00% | 57.14% | +7.14 |
| `gateway/api/routes.py` | 89.83% | 98.31% | +8.47 | 75.00% | 87.50% | +12.50 |
| `gateway/api/schemas.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/bootstrap.py` | 0.00% | 75.00% | +75.00 | 0.00% | 50.00% | +50.00 |
| `gateway/config.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/contracts.py` | 97.98% | 97.98% | +0.00 | 83.33% | 83.33% | +0.00 |
| `gateway/db.py` | 76.92% | 76.92% | +0.00 | 50.00% | 50.00% | +0.00 |
| `gateway/domain/__init__.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/domain/cache.py` | 96.15% | 96.15% | +0.00 | 75.00% | 75.00% | +0.00 |
| `gateway/domain/classification.py` | 93.75% | 93.75% | +0.00 | 87.50% | 87.50% | +0.00 |
| `gateway/domain/routing.py` | 89.58% | 96.53% | +6.94 | 86.11% | 93.06% | +6.94 |
| `gateway/migrate.py` | 100.00% | 100.00% | +0.00 | 100.00% | 100.00% | +0.00 |
| `gateway/models.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/providers/__init__.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/providers/http.py` | 84.95% | 85.92% | +0.97 | 75.00% | 76.47% | +1.47 |
| `gateway/providers/simulator.py` | 88.98% | 88.98% | +0.00 | 72.73% | 72.73% | +0.00 |
| `gateway/security.py` | 97.22% | 100.00% | +2.78 | 87.50% | 100.00% | +12.50 |
| `gateway/services/__init__.py` | — | — | — | — | — | — |
| `gateway/services/cache.py` | 89.04% | 90.41% | +1.37 | 75.93% | 79.63% | +3.70 |
| `gateway/services/events.py` | 100.00% | 100.00% | +0.00 | — | — | — |
| `gateway/services/gateway.py` | 84.91% | 89.27% | +4.36 | 66.30% | 72.46% | +6.16 |
| `gateway/services/health.py` | 87.69% | 87.69% | +0.00 | 78.85% | 78.85% | +0.00 |
| `gateway/services/ledger.py` | 83.22% | 85.31% | +2.10 | 61.11% | 66.67% | +5.56 |
| `gateway/services/postgres.py` | 67.52% | 67.83% | +0.32 | 50.00% | 50.00% | +0.00 |
| `gateway/services/privacy.py` | 100.00% | 100.00% | +0.00 | 100.00% | 100.00% | +0.00 |
| `gateway/services/quota.py` | 88.54% | 88.54% | +0.00 | 55.56% | 55.56% | +0.00 |
| `gateway/services/seed.py` | 100.00% | 100.00% | +0.00 | 100.00% | 100.00% | +0.00 |
| `simulator/__init__.py` | — | — | — | — | — | — |
| `simulator/main.py` | 88.24% | 88.24% | +0.00 | 44.44% | 44.44% | +0.00 |

### Coverage delta — frontend

The baseline had no executable frontend tests and 0% line coverage. **Final V8 coverage is 88.44% lines/statements, 88.07% branches, and 78.21% functions.** “Not measured” is used instead of treating the no-test runner's branch output as meaningful. Branch values for files with 0% line coverage are also marked not meaningful.

| Module | Line before | Line after | Branch before | Branch after |
| --- | ---: | ---: | ---: | ---: |
| `app/error.tsx` | 0.00% | 0.00% | not measured | not meaningful |
| `app/layout.tsx` | 0.00% | 0.00% | not measured | not meaningful |
| `app/loading.tsx` | 0.00% | 0.00% | not measured | not meaningful |
| `app/page.tsx` | 0.00% | 100.00% | not measured | 100.00% |
| `app/api/aggregates/route.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `app/api/policies/route.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `app/api/policies/[name]/route.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `app/api/policies/[name]/rollback/route.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `app/api/requests/[id]/route.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `components/AggregatesPanel.tsx` | 0.00% | 100.00% | not measured | 83.33% |
| `components/Console.tsx` | 0.00% | 0.00% | not measured | not meaningful |
| `components/PoliciesPanel.tsx` | 0.00% | 94.44% | not measured | 82.35% |
| `components/PolicyDiff.tsx` | 0.00% | 100.00% | not measured | 83.72% |
| `components/PolicyEditor.tsx` | 0.00% | 90.95% | not measured | 80.61% |
| `components/RequestInspector.tsx` | 0.00% | 96.03% | not measured | 73.52% |
| `lib/api-client.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `lib/errors.ts` | 0.00% | 100.00% | not measured | 100.00% |
| `lib/format.ts` | 0.00% | 100.00% | not measured | 96.87% |
| `lib/gateway-server.ts` | 0.00% | 99.40% | not measured | 92.98% |
| `lib/normalize.ts` | 0.00% | 98.84% | not measured | 90.00% |
| `lib/types.ts` | 0.00% | 100.00% | not measured | — |

### Slow tests and lint/format

- Every new real-Postgres test can exceed 1s because each intentionally creates an isolated schema and uses real transactions/row locks. The slowest new cases in the final reverse run were cross-tenant idempotency (1.79s), conflicting-body idempotency (1.19s), pre-dispatch persistence failure (1.19s), active-key control (1.09s), owner aggregates (1.06s), and post-settlement persistence failure (1.05s). Use `pytest --durations=0` for the complete per-test list.
- The slowest cases in the final complete backend run were 2.74s or less. Earlier parallel generation produced much longer setup times; those were environment contention, not sleeps or performance assertions.
- Some React interactions exceeded 1s under load: PolicyEditor save was 1.26–1.46s in final runs, and PoliciesPanel returned-revision selection was 1.18–1.20s in coverage/reverse runs. They use real React rendering and user events, not arbitrary waits. Earlier concurrent runs reached 8.53s and 19.28s respectively; final one-worker runs were substantially faster.
- All 10 new Python modules pass `ruff check` and `ruff format --check`; `git diff --check` passes. Frontend `tsc --noEmit` and `next build` pass.
- **Pre-existing lint debt not introduced or fixed here:** `tests/test_api.py` has 15 older Ruff findings (unused imports, old annotation style, nested contexts), and `tests/test_resource_lifecycle_followup.py` has one older import-order finding. New files are clean; unrelated legacy code was not reformatted.

### How to run

```bash
python -m pip install -e '.[test]'
export TEST_DATABASE_URL='postgresql+asyncpg://user:pass@localhost:5432/llm_gateway_test'
pytest
coverage run --branch -m pytest
coverage report -m

cd web
npm ci
npm test
npm run test:coverage -- --maxWorkers=1 --minWorkers=1
npm run typecheck
npm run build
```

Use only a disposable database whose name starts with `llm_gateway_test`; several fixtures drop/recreate schemas. Never use development or production data.

### Top five remaining risk areas

1. **Real Redis behavior:** production Lua quota-window boundaries, missing-TTL keys, and Redis-backed half-open probe races remain unexecuted because no disposable Redis/testcontainer is available. Fake Redis tests cannot prove script atomicity.
2. **Real browser and uncovered console shell:** keyboard focus/scroll behavior, responsive breakpoints, reduced motion, `Console.tsx`, `error.tsx`, `layout.tsx`, and `loading.tsx` still need Playwright/component coverage. `Console.tsx` remains at 0% line coverage.
3. **Live providers and price/usage fidelity:** no paid provider, real network partition, invoice reconciliation, or quality/cost evaluation was performed. Price-change-during-flight and provider-specific timeout behavior remain important follow-ups.
4. **Deployment and migration operations:** Compose tuning overrides, concurrent migration appliers, backup/restore, and production credential rotation are not fully exercised. `gateway/services/postgres.py` also remains comparatively low at 67.83% line and 50.00% branch coverage.
5. **Scale and remaining low-coverage paths:** high-concurrency/large-payload performance, `gateway/db.py` (76.92% line, 50.00% branch), simulator HTTP failure branches (88.24% line, 44.44% branch), and long-running cancellation/reconciliation soak tests remain P2 follow-ups.
