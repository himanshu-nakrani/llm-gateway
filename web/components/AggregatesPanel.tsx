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
        <>
          <div
            className="table-scroll aggregate-scroll"
            aria-busy={loading}
            tabIndex={0}
            role="region"
            aria-label="Tenant aggregate metrics; scroll horizontally for more columns"
          >
            <table className="aggregate-table">
              <caption className="sr-only">
                Gateway-reported request, cache, latency, and spend aggregates by tenant and period.
              </caption>
              <thead>
                <tr>
                  <th scope="col">Tenant</th>
                  <th scope="col">Period</th>
                  <th scope="col" className="numeric">Requests</th>
                  <th scope="col" className="numeric">Errors</th>
                  <th scope="col">Cache</th>
                  <th scope="col" className="numeric">TTFT ms</th>
                  <th scope="col" className="numeric">Full latency ms</th>
                  <th scope="col" className="numeric">Spend USD</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row, index) => (
                  <tr key={`${row.tenant_id}:${row.period ?? "all"}:${index}`}>
                    <td data-label="Tenant">
                      <div className="tenant-cell">
                        <span className="tenant-avatar" aria-hidden="true">
                          {row.tenant_id.slice(0, 2).toUpperCase()}
                        </span>
                        <strong>{row.tenant_id}</strong>
                      </div>
                    </td>
                    <td data-label="Period"><span className="period-badge">{row.period ?? "—"}</span></td>
                    <td data-label="Requests" className="numeric strong">{formatNumber(row.requests)}</td>
                    <td data-label="Errors" className="numeric">
                      <span className={row.errors ? "metric-value warning" : "metric-value"}>
                        {formatNumber(row.errors)}
                      </span>
                    </td>
                    <td data-label="Cache">
                      <div className="metric-stack cache-metrics">
                        <span>Hit {formatNumber(row.cache_hits)}</span>
                        <span>Miss {formatNumber(row.cache_misses)}</span>
                        <span>Bypassed {formatNumber(row.cache_bypassed)}</span>
                        <span>Not attempted {formatNumber(row.cache_not_attempted)}</span>
                      </div>
                    </td>
                    <td data-label="TTFT ms" className="numeric">
                      <div className="metric-stack">
                        <span>Avg {formatNumber(row.ttft_avg_ms)}</span>
                        <span>p50 {formatNumber(row.ttft_p50_ms)}</span>
                        <span>p95 {formatNumber(row.ttft_p95_ms)}</span>
                      </div>
                    </td>
                    <td data-label="Full latency ms" className="numeric">
                      <div className="metric-stack">
                        <span>Avg {formatNumber(row.latency_avg_ms)}</span>
                        <span>p50 {formatNumber(row.latency_p50_ms)}</span>
                        <span>p95 {formatNumber(row.latency_p95_ms)}</span>
                      </div>
                    </td>
                    <td data-label="Spend USD" className="numeric">
                      <div className="metric-stack spend-metrics">
                        <span className="money-primary">Settled {formatMoney(row.settled_usd)}</span>
                        <span>Held {formatMoney(row.held_usd)}</span>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="table-note">
            Latency values are milliseconds. Spend is USD; held amounts are not settled spend.
          </p>
        </>
      ) : null}
    </section>
  );
}
