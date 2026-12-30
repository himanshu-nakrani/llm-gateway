"use client";

import { type FormEvent, useState } from "react";
import { consoleApi } from "@/lib/api-client";
import { getErrorMessage } from "@/lib/errors";
import { displayValue, formatMoney, formatNumber } from "@/lib/format";
import { normalizeRequest } from "@/lib/normalize";
import type { RequestRecord } from "@/lib/types";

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
    <section id="requests" className="panel" aria-labelledby="requests-title">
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

      <form className="request-form" onSubmit={inspect}>
        <label htmlFor="request-id">Request ID</label>
        <div className="request-form-row">
          <input
            id="request-id"
            value={requestId}
            onChange={(event) => setRequestId(event.target.value)}
            placeholder="req_…"
            required
            autoComplete="off"
          />
          <button type="submit" className="button" disabled={loading || !requestId.trim()}>
            {loading ? "Loading…" : "Inspect request"}
          </button>
        </div>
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
            <div>
              <p className="eyebrow">Stored request</p>
              <h3>{record.id}</h3>
            </div>
            <span className="badge">{displayValue(record.status)}</span>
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
                <div className="table-scroll">
                  <table>
                    <thead><tr><th>Endpoint</th><th>Reason</th><th>Phase</th></tr></thead>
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
              <div className="table-scroll">
                <table className="attempt-table">
                  <thead>
                    <tr>
                      <th>#</th>
                      <th>Endpoint</th>
                      <th>Outcome</th>
                      <th>TTFT ms</th>
                      <th>Latency ms</th>
                      <th>Tokens in / out</th>
                      <th>Reservation</th>
                      <th>Settlement</th>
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
                        <td>{displayValue(attempt.outcome)}</td>
                        <td>{formatNumber(attempt.ttft_ms)}</td>
                        <td>{formatNumber(attempt.latency_ms)}</td>
                        <td>
                          {formatNumber(attempt.input_tokens)} / {formatNumber(attempt.output_tokens)}
                        </td>
                        <td>
                          <div className="metric-stack">
                            <span>{displayValue(attempt.reservation_state)}</span>
                            <span>Reserved {formatMoney(attempt.reserved_usd)}</span>
                            <span>Price version {displayValue(attempt.price_version)}</span>
                            <span>Period {displayValue(attempt.budget_period)}</span>
                          </div>
                        </td>
                        <td>
                          <div className="metric-stack">
                            <span>{displayValue(attempt.settlement_state)}</span>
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
            <summary>Stored response JSON</summary>
            <pre>{JSON.stringify(record.raw, null, 2) ?? "null"}</pre>
          </details>
        </div>
      ) : null}
    </section>
  );
}
