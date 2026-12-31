"use client";

import { useCallback, useState } from "react";
import AggregatesPanel from "./AggregatesPanel";
import PoliciesPanel from "./PoliciesPanel";
import RequestInspector from "./RequestInspector";
import { consoleApi } from "@/lib/api-client";
import { getErrorMessage } from "@/lib/errors";
import { formatNumber } from "@/lib/format";
import { normalizeAggregates, normalizePolicies } from "@/lib/normalize";
import type { AggregateRow, Policy } from "@/lib/types";

type Props = {
  initialPolicies: Policy[];
  initialAggregates: AggregateRow[];
  initialPolicyError: string | null;
  initialAggregateError: string | null;
};

export default function Console({
  initialPolicies,
  initialAggregates,
  initialPolicyError,
  initialAggregateError,
}: Props) {
  const [policies, setPolicies] = useState(initialPolicies);
  const [aggregates, setAggregates] = useState(initialAggregates);
  const [policyLoading, setPolicyLoading] = useState(false);
  const [aggregateLoading, setAggregateLoading] = useState(false);
  const [policyError, setPolicyError] = useState(initialPolicyError);
  const [aggregateError, setAggregateError] = useState(initialAggregateError);
  const reportedRequests = aggregates.reduce(
    (total, row) => total + (row.requests ?? 0),
    0,
  );
  const activePolicies = policies.filter((policy) =>
    policy.revisions.some((revision) => revision.is_current),
  ).length;

  const refreshPolicies = useCallback(async (): Promise<boolean> => {
    setPolicyLoading(true);
    setPolicyError(null);
    try {
      const payload = await consoleApi.listPolicies();
      setPolicies(normalizePolicies(payload));
      return true;
    } catch (cause) {
      setPolicyError(getErrorMessage(cause));
      return false;
    } finally {
      setPolicyLoading(false);
    }
  }, []);

  const refreshAggregates = useCallback(async (): Promise<void> => {
    setAggregateLoading(true);
    setAggregateError(null);
    try {
      const payload = await consoleApi.listAggregates();
      setAggregates(normalizeAggregates(payload));
    } catch (cause) {
      setAggregateError(getErrorMessage(cause));
    } finally {
      setAggregateLoading(false);
    }
  }, []);

  return (
    <>
      <a className="skip-link" href="#main-content">Skip to console</a>
      <header className="site-header">
        <div className="header-inner">
          <a className="brand" href="#main-content" aria-label="LLM Gateway console home">
            <span className="brand-mark" aria-hidden="true">LG</span>
            <div>
              <strong>LLM Gateway</strong>
              <span>Admin / operations console</span>
            </div>
          </a>
          <nav className="console-nav" aria-label="Console sections">
            <a href="#aggregates"><span aria-hidden="true">01</span>Aggregates</a>
            <a href="#policies"><span aria-hidden="true">02</span>Policies</a>
            <a href="#requests"><span aria-hidden="true">03</span>Request inspector</a>
          </nav>
        </div>
      </header>

      <main id="main-content" className="container">
        <section className="page-intro" aria-labelledby="console-title">
          <div className="intro-copy">
            <p className="eyebrow">Reversible routing, visible decisions</p>
            <h1 id="console-title">Gateway operations</h1>
            <p>
              Inspect actual tenant aggregates and stored decision records, edit
              versioned policies, and explicitly publish or roll back revisions.
            </p>
          </div>
          <div className="intro-note">
            <span className="status-dot" aria-hidden="true" />
            <div>
              <strong>Operations, with evidence</strong>
              <span>Gateway-reported metrics · stored decisions · explicit changes</span>
            </div>
          </div>
        </section>

        <section className="overview-grid" aria-label="Console overview">
          <a className="overview-card" href="#aggregates">
            <span className="overview-label">Tenant periods</span>
            <strong>{formatNumber(aggregates.length)}</strong>
            <span>Aggregate rows returned</span>
          </a>
          <a className="overview-card" href="#aggregates">
            <span className="overview-label">Reported requests</span>
            <strong>{formatNumber(reportedRequests)}</strong>
            <span>Across the returned periods</span>
          </a>
          <a className="overview-card" href="#policies">
            <span className="overview-label">Policy documents</span>
            <strong>{formatNumber(policies.length)}</strong>
            <span>Versioned configurations</span>
          </a>
          <a className="overview-card" href="#policies">
            <span className="overview-label">Active policies</span>
            <strong>{formatNumber(activePolicies)}</strong>
            <span>With a current revision</span>
          </a>
        </section>

        <AggregatesPanel
          rows={aggregates}
          loading={aggregateLoading}
          error={aggregateError}
          onRefresh={refreshAggregates}
        />
        <PoliciesPanel
          policies={policies}
          loading={policyLoading}
          error={policyError}
          onRefresh={refreshPolicies}
        />
        <RequestInspector />
      </main>

      <footer className="site-footer">
        <div className="container footer-inner">
          <span className="footer-mark" aria-hidden="true">LG</span>
          <p>
            Credentials stay on the Next.js server. Deploy behind operator authentication;
            the gateway remains authoritative for authorization.
          </p>
        </div>
      </footer>
    </>
  );
}
