# Intelligent LLM Gateway & Router

Send a request within a budget: eligibility first (tenant policy, data class, region, context, tools), then cheapest model clearing the quality floor within deadline.

## First release
- Two endpoints, one text API, exact tenant-scoped caching, rule-based policy
- Atomic budget reservation + settlement ledger, one settlement per attempt
- Streaming integrity: no second completion after visible output
- Policy revisions with cohort rollout + rollback, in-flight pinned

## Evaluation
1,000 labelled prompts (400 tune / 600 held-out); target >=20% spend cut vs strong model, <=2pt pass-rate drop; 50 rps simulator, p95 overhead <40ms.

---
Private portfolio project. Spec: GenAI Project Specifications (2026-12-29). Build order across portfolio: llm-eval-platform -> ai-sre-agent -> multi-agent-execution (with Aegis) -> llm-gateway.
