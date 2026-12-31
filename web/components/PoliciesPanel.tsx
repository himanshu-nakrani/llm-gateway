"use client";

import { useState } from "react";
import PolicyDiff from "./PolicyDiff";
import PolicyEditor from "./PolicyEditor";
import { formatDate, formatNumber } from "@/lib/format";
import type { Policy } from "@/lib/types";

type Props = {
  policies: Policy[];
  loading: boolean;
  error: string | null;
  onRefresh: () => Promise<boolean>;
};

export default function PoliciesPanel({
  policies,
  loading,
  error,
  onRefresh,
}: Props) {
  const [nameChoice, setNameChoice] = useState("");
  const [revisionChoice, setRevisionChoice] = useState<number | null>(null);
  const [mutationNotice, setMutationNotice] = useState<string | null>(null);
  const policy = policies.find((item) => item.name === nameChoice) ?? policies[0];
  const revision =
    policy?.revisions.find((item) => item.revision === revisionChoice) ??
    policy?.revisions[0];

  async function handleChanged(returnedRevision?: number): Promise<boolean> {
    const refreshed = await onRefresh();
    if (returnedRevision !== undefined) setRevisionChoice(returnedRevision);
    return refreshed;
  }

  return (
    <section id="policies" className="panel" aria-labelledby="policies-title">
      <div className="panel-heading">
        <div>
          <p className="eyebrow">Policy administration</p>
          <h2 id="policies-title">Revisions, editor, and rollout controls</h2>
          <p className="muted">
            Stored revisions come from <code>GET /v1/policies</code>. Saves use
            optimistic revision checks; cohort activation and rollback are separate
            explicit requests.
          </p>
        </div>
        <button
          type="button"
          className="button secondary"
          onClick={() => {
            setMutationNotice(null);
            void onRefresh();
          }}
          disabled={loading}
        >
          {loading ? "Refreshing…" : "Refresh policies"}
        </button>
      </div>

      {error ? <div className="alert error" role="alert">{error}</div> : null}
      {loading && policies.length === 0 ? (
        <div className="state" role="status">Loading stored policy revisions…</div>
      ) : null}
      {!loading && !error && policies.length === 0 ? (
        <div className="state">
          <strong>No policy revisions returned.</strong>
          <span>The policy list is empty, so there is no document to edit or publish.</span>
        </div>
      ) : null}

      {policy && revision ? (
        <div className="policy-workspace" aria-busy={loading}>
          <div className="policy-toolbar">
            <label>
              Policy
              <select
                value={policy.name}
                onChange={(event) => {
                  setMutationNotice(null);
                  setNameChoice(event.target.value);
                  setRevisionChoice(null);
                }}
              >
                {policies.map((item) => (
                  <option key={item.name} value={item.name}>{item.name}</option>
                ))}
              </select>
            </label>
            <label>
              Editing revision
              <select
                value={revision.revision}
                onChange={(event) => {
                  setMutationNotice(null);
                  setRevisionChoice(Number(event.target.value));
                }}
              >
                {policy.revisions.map((item) => (
                  <option key={item.revision} value={item.revision}>
                    r{item.revision}{item.is_current ? " — current" : ""}
                  </option>
                ))}
              </select>
            </label>
            <div className="revision-meta" aria-label="Selected revision metadata">
              <span className={revision.is_current ? "badge current" : "badge"}>
                {revision.is_current ? "Current" : "Not current"}
              </span>
              <span>Cohort {formatNumber(revision.cohort_percent)}%</span>
              <span>Created {formatDate(revision.created_at)}</span>
            </div>
          </div>

          <section className="card" aria-labelledby="history-title">
            <div className="card-heading">
              <div>
                <h3 id="history-title">Stored revision history</h3>
                <p className="muted">Select any immutable revision to inspect or edit.</p>
              </div>
            </div>
            <div
              className="table-scroll"
              tabIndex={0}
              role="region"
              aria-label="Stored policy revision history"
            >
              <table>
                <caption className="sr-only">Immutable revisions for the selected policy.</caption>
                <thead>
                  <tr>
                    <th scope="col">Revision</th>
                    <th scope="col">Status</th>
                    <th scope="col" className="numeric">Cohort</th>
                    <th scope="col">Created (UTC)</th>
                    <th scope="col">Created by</th>
                    <th scope="col">Action</th>
                  </tr>
                </thead>
                <tbody>
                  {policy.revisions.map((item) => (
                    <tr key={item.revision} className={item.revision === revision.revision ? "selected-row" : ""}>
                      <td className="strong">r{item.revision}</td>
                      <td>{item.is_current ? "Current" : "Stored"}</td>
                      <td className="numeric">{formatNumber(item.cohort_percent)}%</td>
                      <td>{formatDate(item.created_at)}</td>
                      <td>{item.created_by ?? "—"}</td>
                      <td>
                        <button
                          type="button"
                          className="button secondary small-button"
                          onClick={() => {
                            setMutationNotice(null);
                            setRevisionChoice(item.revision);
                          }}
                        >
                          Inspect / edit
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          {mutationNotice ? (
            <div className="alert success policy-mutation-notice" role="status">
              {mutationNotice}
            </div>
          ) : null}

          <PolicyEditor
            key={`policy-editor:${policy.name}:${revision.revision}`}
            name={policy.name}
            revision={revision}
            revisions={policy.revisions}
            onChanged={handleChanged}
            onNotice={setMutationNotice}
          />

          <PolicyDiff
            key={`policy-diff:${policy.name}:${revision.revision}`}
            revisions={policy.revisions}
            selectedRevision={revision.revision}
          />
        </div>
      ) : null}
    </section>
  );
}
