"use client";

import { useState } from "react";
import type { PolicyDocument, PolicyRevision } from "@/lib/types";

type Props = {
  revisions: PolicyRevision[];
  selectedRevision: number;
};

type DiffRow = {
  path: string;
  before: unknown;
  after: unknown;
};

function collectDiff(
  before: unknown,
  after: unknown,
  path: string,
  rows: DiffRow[],
): void {
  if (JSON.stringify(before) === JSON.stringify(after)) return;
  const beforeObject =
    before !== null && typeof before === "object" && !Array.isArray(before)
      ? (before as Record<string, unknown>)
      : null;
  const afterObject =
    after !== null && typeof after === "object" && !Array.isArray(after)
      ? (after as Record<string, unknown>)
      : null;

  if (beforeObject && afterObject) {
    const keys = new Set([...Object.keys(beforeObject), ...Object.keys(afterObject)]);
    for (const key of keys) {
      collectDiff(
        beforeObject[key],
        afterObject[key],
        path ? `${path}.${key}` : key,
        rows,
      );
    }
    return;
  }
  rows.push({ path: path || "document", before, after });
}

function diffDocuments(before: PolicyDocument, after: PolicyDocument): DiffRow[] {
  const rows: DiffRow[] = [];
  collectDiff(before, after, "", rows);
  return rows;
}

function diffValue(value: unknown): string {
  if (value === undefined) return "Not set";
  if (value === null) return "null";
  if (typeof value === "string") return value;
  return JSON.stringify(value) ?? String(value);
}

export default function PolicyDiff({ revisions, selectedRevision }: Props) {
  const selected = revisions.find((item) => item.revision === selectedRevision);
  const alternative = revisions.find((item) => item.revision !== selectedRevision);
  const [fromRevision, setFromRevision] = useState(() =>
    String(alternative?.revision ?? selectedRevision),
  );
  const [toRevision, setToRevision] = useState(() => String(selectedRevision));

  if (!selected || revisions.length < 2) {
    return (
      <section className="card" aria-labelledby="diff-title">
        <h3 id="diff-title">Revision diff</h3>
        <div className="state compact">
          Only one stored revision is available; there is no cross-revision diff.
        </div>
      </section>
    );
  }

  const from = revisions.find((item) => item.revision === Number(fromRevision)) ?? selected;
  const to = revisions.find((item) => item.revision === Number(toRevision)) ?? selected;
  const rows = diffDocuments(from.document, to.document);

  return (
    <section className="card" aria-labelledby="diff-title">
      <div className="card-heading">
        <div>
          <h3 id="diff-title">Revision diff</h3>
          <p className="muted">Compare the stored documents field by field.</p>
        </div>
      </div>
      <div className="inline-fields">
        <label>
          From revision
          <select value={fromRevision} onChange={(event) => setFromRevision(event.target.value)}>
            {revisions.map((item) => (
              <option key={item.revision} value={item.revision}>r{item.revision}</option>
            ))}
          </select>
        </label>
        <label>
          To revision
          <select value={toRevision} onChange={(event) => setToRevision(event.target.value)}>
            {revisions.map((item) => (
              <option key={item.revision} value={item.revision}>r{item.revision}</option>
            ))}
          </select>
        </label>
      </div>

      {rows.length === 0 ? (
        <div className="state compact">These revisions have identical policy documents.</div>
      ) : (
        <div
          className="table-scroll"
          tabIndex={0}
          role="region"
          aria-label={`Policy document diff from r${from.revision} to r${to.revision}`}
        >
          <table className="diff-table">
            <caption className="sr-only">
              Field-by-field policy document changes from revision {from.revision} to revision {to.revision}.
            </caption>
            <thead>
              <tr>
                <th scope="col">Field</th>
                <th scope="col">r{from.revision}</th>
                <th scope="col">r{to.revision}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.path}>
                  <td><code>{row.path}</code></td>
                  <td><span className="diff-value old">{diffValue(row.before)}</span></td>
                  <td><span className="diff-value new">{diffValue(row.after)}</span></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
