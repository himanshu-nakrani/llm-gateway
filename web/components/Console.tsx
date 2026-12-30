"use client";

import { useCallback, useState } from "react";
import AggregatesPanel from "./AggregatesPanel";
import PoliciesPanel from "./PoliciesPanel";
import RequestInspector from "./RequestInspector";
import { consoleApi } from "@/lib/api-client";
import { getErrorMessage } from "@/lib/errors";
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
          <div className="brand">
            <span className="brand-mark" aria-hidden="true">LG</span>
            <div>
              <strong>LLM Gateway</strong>
              <span>Admin / operations console</span>
            </div>
          </div>
          <nav aria-label="Console sections">
            <a href="#aggregates">Aggregates</a>
            <a href="#policies">Policies</a>
            <a href="#requests">Request inspector</a>
          </nav>
        </div>
      </header>

      <main id="main-content" className="container">
        <div className="page-intro">
          <p className="eyebrow">Reversible routing, visible decisions</p>
          <h1>Gateway operations</h1>
          <p>
            Inspect actual tenant aggregates and stored decision records, edit
            versioned policies, and explicitly publish or roll back revisions.
          </p>
        </div>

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
        <div className="container">
          Gateway credentials stay on the Next.js server. Policies and aggregates use
          the admin token; request inspection requires a separate nonblank owner token.
          Deploy this console behind operator authentication; the gateway remains
          authoritative for authorization.
        </div>
      </footer>
    </>
  );
}
