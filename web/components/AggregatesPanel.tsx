"use client";

import { formatMoney, formatNumber } from "@/lib/format";
import type { AggregateRow } from "@/lib/types";

type Props = {
  rows: AggregateRow[];
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
};

export default function AggregatesPanel({
  rows,
  loading,
  error,
  onRefresh,
}: Props) {
  return (
    <section id="aggregates" className="panel" aria-labelledby="aggregates-title">
      <div className="panel-heading">
        <div>
          <p className="eyebrow">Operations</p>
          <h2 id="aggregates-title">Per-tenant aggregates</h2>
          <p className="muted">
            Rows returned by <code>GET /v1/ops/aggregates</code>. These are
            gateway-reported values, not measured targets or quality claims.
          </p>
        </div>
        <button
          type="button"
          className="button secondary"
          onClick={onRefresh}
          disabled={loading}
        >
          {loading ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      {error ? <div className="alert error" role="alert">{error}</div> : null}
      {loading && rows.length === 0 ? (
        <div className="state" role="status">Loading tenant aggregates…</div>
      ) : null}
      {!loading && !error && rows.length === 0 ? (
        <div className="state">
          <strong>No aggregate rows returned.</strong>
          <span>The gateway has no tenant rows to display for this query.</span>
        </div>
      ) : null}

      {rows.length > 0 ? (
        <div className="table-scroll" aria-busy={loading}>
          <table>
            <thead>
              <tr>
                <th>Tenant</th>
                <th>Period</th>
                <th>Requests</th>
                <th>Errors</th>
                <th>Cache</th>
                <th>TTFT ms</th>
                <th>Full latency ms</th>
                <th>Spend USD</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={`${row.tenant_id}:${row.period ?? "all"}:${index}`}>
                  <td className="strong">{row.tenant_id}</td>
                  <td>{row.period ?? "—"}</td>
                  <td>{formatNumber(row.requests)}</td>
                  <td>{formatNumber(row.errors)}</td>
                  <td>
                    <div className="metric-stack">
                      <span>Hit {formatNumber(row.cache_hits)}</span>
                      <span>Miss {formatNumber(row.cache_misses)}</span>
                      <span>Bypassed {formatNumber(row.cache_bypassed)}</span>
                      <span>Not attempted {formatNumber(row.cache_not_attempted)}</span>
                    </div>
                  </td>
                  <td>
                    <div className="metric-stack">
                      <span>Avg {formatNumber(row.ttft_avg_ms)}</span>
                      <span>p50 {formatNumber(row.ttft_p50_ms)}</span>
                      <span>p95 {formatNumber(row.ttft_p95_ms)}</span>
                    </div>
                  </td>
                  <td>
                    <div className="metric-stack">
                      <span>Avg {formatNumber(row.latency_avg_ms)}</span>
                      <span>p50 {formatNumber(row.latency_p50_ms)}</span>
                      <span>p95 {formatNumber(row.latency_p95_ms)}</span>
                    </div>
                  </td>
                  <td>
                    <div className="metric-stack">
                      <span>Settled {formatMoney(row.settled_usd)}</span>
                      <span>Held {formatMoney(row.held_usd)}</span>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </section>
  );
}
