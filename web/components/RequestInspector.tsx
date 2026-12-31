"use client";

import { type FormEvent, useState } from "react";
import { consoleApi } from "@/lib/api-client";
import { getErrorMessage } from "@/lib/errors";
import { displayValue, formatMoney, formatNumber } from "@/lib/format";
import { normalizeRequest } from "@/lib/normalize";
import type { RequestRecord } from "@/lib/types";

function statusTone(value: string | undefined): string {
  const status = value?.toLowerCase() ?? "";
  if (["succeeded", "completed", "settled"].includes(status)) return "success";
  if (["failed", "interrupted", "cancelled", "error"].includes(status)) return "danger";
  if (["pending", "held", "running", "reserved", "reconciliation_required"].includes(status)) {
    return "warning";
  }
  return "";
}

export default function RequestInspector() {
  const [requestId, setRequestId] = useState("");
  const [record, setRecord] = useState<RequestRecord | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function inspect(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const id = requestId.trim();
    if (!id) return;

    setLoading(true);
    setError(null);
    setRecord(null);
    try {
      const payload = await consoleApi.getRequest(id);
      setRecord(normalizeRequest(payload));
    } catch (cause) {
      setError(getErrorMessage(cause));
    } finally {
      setLoading(false);
    }
  }

  return (
    <section id="requests" className="panel" aria-labelledby="requests-title" aria-busy={loading}>
      <div className="panel-heading">
        <div>
          <p className="eyebrow">Decision record</p>
          <h2 id="requests-title">Owner request inspector</h2>
          <p className="muted">
            Loads the stored record from <code>GET /v1/requests/{'{id}'}</code>
            using a nonblank <code>GATEWAY_OWNER_TOKEN</code> configured on the
            Next.js server. The gateway enforces ownership; this console does not
            perform audited admin elevation or recompute routing decisions.
          </p>
        </div>
      </div>

      <form className="request-form" onSubmit={inspect} aria-busy={loading}>
        <div className="request-form-label">
          <label htmlFor="request-id">Request ID</label>
          <span className="field-hint" id="request-id-hint">Gateway-issued identifier</span>
        </div>
        <div className="request-form-row">
          <input
            id="request-id"
            value={requestId}
            onChange={(event) => setRequestId(event.target.value)}
            placeholder="req_…"
            required
            autoComplete="off"
            aria-describedby="request-id-hint"
          />
          <button type="submit" className="button" disabled={loading || !requestId.trim()}>
            {loading ? "Loading…" : "Inspect request"}
          </button>
        </div>
        <p className="field-hint request-form-hint">
          Inspect the stored route and ledger evidence; this does not recompute the decision.
        </p>
      </form>

      {error ? <div className="alert error" role="alert">{error}</div> : null}
      {loading ? <div className="state" role="status">Loading stored request record…</div> : null}
      {!loading && !error && !record ? (
        <div className="state">
          <strong>No request loaded.</strong>
          <span>Enter an ID to inspect its actual stored route and ledger records.</span>
        </div>
      ) : null}

      {record ? (
        <div className="request-record">
          <div className="record-title">
            <div className="record-identity">
              <p className="eyebrow">Stored request</p>
              <h3><code>{record.id}</code></h3>
            </div>
            <div className="record-actions">
              <span className={`badge status-badge ${statusTone(record.status)}`}>
                {displayValue(record.status)}
              </span>
              <button
                type="button"
                className="button secondary small-button"
                onClick={() => {
                  setRequestId("");
                  setRecord(null);
                  setError(null);
                }}
              >
                Clear
              </button>
            </div>
          </div>

          <dl className="definition-grid">
            <div><dt>Correlation ID</dt><dd><code>{displayValue(record.correlation_id)}</code></dd></div>
            <div><dt>Tenant</dt><dd>{displayValue(record.tenant_id)}</dd></div>
            <div><dt>Policy</dt><dd>{displayValue(record.policy_name)}</dd></div>
            <div><dt>Policy revision</dt><dd>{displayValue(record.policy_revision)}</dd></div>
            <div><dt>Task type</dt><dd>{displayValue(record.task_type)}</dd></div>
            <div><dt>Data class</dt><dd>{displayValue(record.data_class)}</dd></div>
          </dl>

          <div className="detail-grid">
            <section className="card">
              <h3>Stored route</h3>
              {record.route ? (
                <dl className="definition-list">
                  <div><dt>Endpoint</dt><dd>{displayValue(record.route.endpoint)}</dd></div>
                  <div><dt>Model</dt><dd>{displayValue(record.route.model)}</dd></div>
                  <div><dt>Selected reason</dt><dd>{displayValue(record.selected_reason)}</dd></div>
                </dl>
              ) : (
                <p className="state compact">No selected route is stored on this record.</p>
              )}
            </section>

            <section className="card">
              <h3>Exact cache</h3>
              <dl className="definition-list">
                <div><dt>Status</dt><dd>{displayValue(record.cache.status)}</dd></div>
                <div><dt>Reason</dt><dd>{displayValue(record.cache.reason)}</dd></div>
              </dl>
              <p className="muted small">Eligibility is a distinct phase before any cache lookup.</p>
            </section>
          </div>

          <div className="detail-grid">
            <section className="card">
              <h3>Eligible endpoints</h3>
              {record.eligible.length > 0 ? (
                <ul className="chip-list">
                  {record.eligible.map((endpoint) => <li key={endpoint}>{endpoint}</li>)}
                </ul>
              ) : (
                <p className="state compact">No eligible endpoint list is stored.</p>
              )}
            </section>

            <section className="card">
              <h3>Eligibility and exclusion reasons</h3>
              {record.excluded.length > 0 ? (
                <div
                  className="table-scroll"
                  tabIndex={0}
                  role="region"
                  aria-label="Endpoint eligibility exclusions"
                >
                  <table>
                    <thead><tr><th scope="col">Endpoint</th><th scope="col">Reason</th><th scope="col">Phase</th></tr></thead>
                    <tbody>
                      {record.excluded.map((exclusion, index) => (
                        <tr key={`${exclusion.endpoint_id}:${exclusion.reason_code}:${index}`}>
                          <td>{displayValue(exclusion.endpoint_id)}</td>
                          <td><code>{displayValue(exclusion.reason_code)}</code></td>
                          <td>{displayValue(exclusion.phase)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p className="state compact">No exclusions are stored on this record.</p>
              )}
            </section>
          </div>

          <section className="card">
            <h3>Attempts, reservations, and settlements</h3>
            {record.attempts.length > 0 ? (
              <div
                className="table-scroll"
                tabIndex={0}
                role="region"
                aria-label="Provider attempts, reservations, and settlements; scroll horizontally for more columns"
              >
                <table className="attempt-table">
                  <thead>
                    <tr>
                      <th scope="col">#</th>
                      <th scope="col">Endpoint</th>
                      <th scope="col">Outcome</th>
                      <th scope="col" className="numeric">TTFT ms</th>
                      <th scope="col" className="numeric">Latency ms</th>
                      <th scope="col" className="numeric">Tokens in / out</th>
                      <th scope="col">Reservation</th>
                      <th scope="col">Settlement</th>
                    </tr>
                  </thead>
                  <tbody>
                    {record.attempts.map((attempt, index) => (
                      <tr key={attempt.attempt_id ?? `${attempt.ordinal}:${index}`}>
                        <td>{attempt.ordinal}</td>
                        <td>
                          <div className="metric-stack">
                            <span>{displayValue(attempt.endpoint_id)}</span>
                            {attempt.attempt_id ? <small><code>{attempt.attempt_id}</code></small> : null}
                          </div>
                        </td>
                        <td><span className={`badge status-badge ${statusTone(attempt.outcome)}`}>{displayValue(attempt.outcome)}</span></td>
                        <td className="numeric">{formatNumber(attempt.ttft_ms)}</td>
                        <td className="numeric">{formatNumber(attempt.latency_ms)}</td>
                        <td className="numeric">
                          {formatNumber(attempt.input_tokens)} / {formatNumber(attempt.output_tokens)}
                        </td>
                        <td>
                          <div className="metric-stack">
                            <span className={`badge status-badge ${statusTone(attempt.reservation_state)}`}>{displayValue(attempt.reservation_state)}</span>
                            <span>Reserved {formatMoney(attempt.reserved_usd)}</span>
                            <span>Price version {displayValue(attempt.price_version)}</span>
                            <span>Period {displayValue(attempt.budget_period)}</span>
                          </div>
                        </td>
                        <td>
                          <div className="metric-stack">
                            <span className={`badge status-badge ${statusTone(attempt.settlement_state)}`}>{displayValue(attempt.settlement_state)}</span>
                            <span>Settled {formatMoney(attempt.settled_usd)}</span>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="state compact">No provider attempts are stored. A cache hit or pre-dispatch refusal can have none.</p>
            )}
          </section>

          <details className="raw-record">
            <summary><span>Stored response JSON</span><span className="summary-hint">Raw gateway record</span></summary>
            <pre>{JSON.stringify(record.raw, null, 2) ?? "null"}</pre>
          </details>
        </div>
      ) : null}
    </section>
  );
}
