"use client";

import { type FormEvent, useState } from "react";
import { consoleApi } from "@/lib/api-client";
import { getErrorMessage } from "@/lib/errors";
import {
  DATA_CLASSES,
  type DataClass,
  type PolicyDocument,
  type PolicyRevision,
} from "@/lib/types";

type Props = {
  name: string;
  revision: PolicyRevision;
  revisions: PolicyRevision[];
  onChanged: (returnedRevision?: number) => Promise<boolean>;
  onNotice: (notice: string | null) => void;
};

type Busy = "save" | "publish" | "rollback" | null;

type Confirmation =
  | { kind: "publish"; target: number; cohort: number }
  | { kind: "rollback"; target: number };

type QualityFloorDraft = {
  taskType: string;
  floor: string;
};

type Draft = {
  eligibleEndpoints: string;
  allowedRegions: string;
  dataClassRules: Record<DataClass, { enabled: boolean; endpoints: string }>;
  qualityFloors: QualityFloorDraft[];
  defaultQualityFloor: string;
  budgetPeriod: string;
  budgetReference: string;
  cacheEnabled: boolean;
  cacheTtlSeconds: string;
  cacheDataVersion: string;
  cacheDeterministicOnly: boolean;
  failFastOnDeadline: boolean;
  maxInputTokens: string;
  maxOutputTokens: string;
  retryBudget: string;
  taskType: string;
};

function toDraft(document: PolicyDocument): Draft {
  const dataClassRules = {} as Draft["dataClassRules"];
  for (const dataClass of DATA_CLASSES) {
    const endpoints = document.data_class_rules[dataClass];
    dataClassRules[dataClass] = {
      enabled: endpoints !== undefined,
      endpoints: endpoints?.join("\n") ?? "",
    };
  }

  return {
    eligibleEndpoints: document.eligible_endpoints.join("\n"),
    allowedRegions: document.allowed_regions.join("\n"),
    dataClassRules,
    qualityFloors: Object.entries(document.quality_floors).map(([taskType, floor]) => ({
      taskType,
      floor: String(floor),
    })),
    defaultQualityFloor: String(document.default_quality_floor),
    budgetPeriod: document.budget_period,
    budgetReference: document.budget_reference ?? "",
    cacheEnabled: document.cache.enabled,
    cacheTtlSeconds: String(document.cache.ttl_seconds),
    cacheDataVersion: document.cache.data_version,
    cacheDeterministicOnly: document.cache.deterministic_only,
    failFastOnDeadline: document.fail_fast_on_deadline,
    maxInputTokens: String(document.max_input_tokens),
    maxOutputTokens: String(document.max_output_tokens),
    retryBudget: String(document.retry_budget),
    taskType: document.task_type,
  };
}

function parseList(value: string): string[] {
  return Array.from(
    new Set(
      value
        .split(/[\n,]/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  );
}

function readNumber(
  value: string,
  label: string,
  options: { min: number; max?: number; integer?: boolean } = { min: 0 },
): number {
  const parsed = Number(value);
  const integerInvalid = options.integer === true && !Number.isInteger(parsed);
  if (
    value.trim() === "" ||
    !Number.isFinite(parsed) ||
    integerInvalid ||
    parsed < options.min ||
    (options.max !== undefined && parsed > options.max)
  ) {
    const range = options.max === undefined ? `at least ${options.min}` : `${options.min}–${options.max}`;
    throw new Error(`${label} must be ${options.integer ? "an integer " : ""}in the range ${range}.`);
  }
  return parsed;
}

function buildDocument(draft: Draft): PolicyDocument {
  const eligibleEndpoints = parseList(draft.eligibleEndpoints);
  if (eligibleEndpoints.length === 0) {
    throw new Error("Add at least one eligible endpoint.");
  }
  if (!draft.taskType.trim()) throw new Error("Task type is required.");
  if (!draft.budgetPeriod.trim()) throw new Error("Budget period is required.");
  if (!draft.cacheDataVersion.trim()) throw new Error("Cache data version is required.");

  const dataClassRules: PolicyDocument["data_class_rules"] = {};
  for (const dataClass of DATA_CLASSES) {
    const rule = draft.dataClassRules[dataClass];
    if (rule.enabled) dataClassRules[dataClass] = parseList(rule.endpoints);
  }

  const qualityFloors: Record<string, number> = {};
  for (const row of draft.qualityFloors) {
    const taskType = row.taskType.trim();
    if (!taskType) throw new Error("Every quality floor row needs a task type.");
    if (qualityFloors[taskType] !== undefined) {
      throw new Error(`Quality floor for “${taskType}” is duplicated.`);
    }
    qualityFloors[taskType] = readNumber(row.floor, `Quality floor for ${taskType}`, {
      min: 0,
      max: 1,
    });
  }

  return {
    eligible_endpoints: eligibleEndpoints,
    data_class_rules: dataClassRules,
    allowed_regions: parseList(draft.allowedRegions),
    quality_floors: qualityFloors,
    default_quality_floor: readNumber(
      draft.defaultQualityFloor,
      "Default quality floor",
      { min: 0, max: 1 },
    ),
    budget_period: draft.budgetPeriod.trim(),
    budget_reference: draft.budgetReference.trim() || null,
    cache: {
      enabled: draft.cacheEnabled,
      ttl_seconds: readNumber(draft.cacheTtlSeconds, "Cache TTL", {
        min: 1,
        max: 86_400,
        integer: true,
      }),
      data_version: draft.cacheDataVersion.trim(),
      deterministic_only: draft.cacheDeterministicOnly,
    },
    fail_fast_on_deadline: draft.failFastOnDeadline,
    max_input_tokens: readNumber(draft.maxInputTokens, "Maximum input tokens", {
      min: 1,
      integer: true,
    }),
    max_output_tokens: readNumber(draft.maxOutputTokens, "Maximum output tokens", {
      min: 1,
      integer: true,
    }),
    retry_budget: readNumber(draft.retryBudget, "Retry budget", {
      min: 0,
      max: 1,
      integer: true,
    }),
    task_type: draft.taskType.trim(),
  };
}

export default function PolicyEditor({
  name,
  revision,
  revisions,
  onChanged,
  onNotice,
}: Props) {
  const [draft, setDraft] = useState<Draft>(() => toDraft(revision.document));
  const [cohortPercent, setCohortPercent] = useState(String(revision.cohort_percent));
  const currentRevision = revisions.find((item) => item.is_current) ?? revision;
  const rollbackRevisions = revisions
    .filter((item) => item.revision < currentRevision.revision && !item.is_current)
    .sort((left, right) => right.revision - left.revision);
  const latestRevision = revisions.reduce(
    (latest, item) => Math.max(latest, item.revision),
    revision.revision,
  );
  const deploymentVersion = revisions[0]?.deployment_version ?? revision.deployment_version;
  const [rollbackTarget, setRollbackTarget] = useState("");
  const selectedRollbackTarget = rollbackRevisions.some(
    (item) => String(item.revision) === rollbackTarget,
  )
    ? rollbackTarget
    : String(rollbackRevisions[0]?.revision ?? "");
  const isFullTraffic = cohortPercent.trim() !== "" && Number(cohortPercent) === 100;
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [error, setError] = useState<string | null>(null);

  async function completeMutation(
    kind: Exclude<Busy, null>,
    operation: () => Promise<unknown>,
  ): Promise<void> {
    setBusy(kind);
    setError(null);
    onNotice(null);
    try {
      const payload = await operation();
      const body =
        payload !== null && typeof payload === "object" && !Array.isArray(payload)
          ? (payload as Record<string, unknown>)
          : {};
      const returnedRevision = body.revision ?? body.new_revision ?? body.policy_revision;
      const refreshed = await onChanged(
        typeof returnedRevision === "number" ? returnedRevision : undefined,
      );
      const correlationId = body.correlation_id;
      const action =
        kind === "save" ? "Revision save" : kind === "publish" ? "Cohort publish" : "Rollback";
      const details = [
        `${action} accepted by the gateway.`,
        returnedRevision !== undefined ? `Returned revision: ${String(returnedRevision)}.` : "",
        typeof correlationId === "string" ? `Correlation ID: ${correlationId}.` : "",
        refreshed ? "Policy list refreshed." : "The policy list refresh failed; see the panel error.",
      ].filter(Boolean);
      onNotice(details.join(" "));
    } catch (cause) {
      setError(getErrorMessage(cause));
    } finally {
      setBusy(null);
    }
  }

  async function save(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    let document: PolicyDocument;
    try {
      document = buildDocument(draft);
    } catch (cause) {
      onNotice(null);
      setError(getErrorMessage(cause));
      return;
    }

    await completeMutation("save", () =>
      consoleApi.updatePolicy(name, {
        document,
        base_revision: latestRevision,
        cohort_percent: null,
        activate_revision: null,
      }),
    );
  }

  async function performPublish(cohort: number): Promise<void> {
    await completeMutation("publish", () =>
      consoleApi.updatePolicy(name, {
        document: revision.document,
        base_revision: latestRevision,
        base_deployment_version: deploymentVersion,
        cohort_percent: cohort,
        activate_revision: revision.revision,
      }),
    );
  }

  async function publish(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    let cohort: number;
    try {
      cohort = readNumber(cohortPercent, "Cohort percent", {
        min: 0,
        max: 100,
        integer: true,
      });
    } catch (cause) {
      onNotice(null);
      setError(getErrorMessage(cause));
      return;
    }

    if (cohort === 100) {
      setError(null);
      onNotice(null);
      setConfirmation({ kind: "publish", target: revision.revision, cohort });
      return;
    }
    await performPublish(cohort);
  }

  async function performRollback(activateRevision: number): Promise<void> {
    await completeMutation("rollback", () =>
      consoleApi.rollbackPolicy(name, {
        activate_revision: activateRevision,
        base_revision: currentRevision.revision,
        base_deployment_version: deploymentVersion,
      }),
    );
  }

  async function rollback(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const activateRevision = Number(selectedRollbackTarget);
    if (!rollbackRevisions.some((item) => item.revision === activateRevision)) {
      setError("Choose an earlier stored revision to activate.");
      return;
    }
    setError(null);
    onNotice(null);
    setConfirmation({ kind: "rollback", target: activateRevision });
  }

  async function confirmMutation(): Promise<void> {
    const pending = confirmation;
    if (!pending) return;
    setConfirmation(null);
    if (pending.kind === "publish") {
      await performPublish(pending.cohort);
    } else {
      await performRollback(pending.target);
    }
  }

  return (
    <section className="card editor-card" aria-labelledby="editor-title">
      <div className="card-heading">
        <div>
          <h3 id="editor-title">Full policy editor</h3>
          <p className="muted">
            Editing stored r{revision.revision}. Document revisions protect against
            silently overwriting a newer edit; deployment mutations use a separate check.
          </p>
        </div>
        <span className="badge">
          base r{latestRevision} · deployment v{deploymentVersion}
        </span>
      </div>

      {error ? <div className="alert error" role="alert">{error}</div> : null}

      <form onSubmit={save}>
        <fieldset disabled={busy !== null}>
          <legend>Routing and eligibility</legend>
          <div className="form-grid">
            <label>
              Task type
              <input
                value={draft.taskType}
                onChange={(event) => setDraft({ ...draft, taskType: event.target.value })}
                required
                maxLength={64}
              />
            </label>
            <label>
              Budget period
              <input
                value={draft.budgetPeriod}
                onChange={(event) => setDraft({ ...draft, budgetPeriod: event.target.value })}
                required
                maxLength={64}
              />
            </label>
            <label className="span-2">
              Eligible endpoint IDs <span className="label-hint">one per line or comma-separated</span>
              <textarea
                value={draft.eligibleEndpoints}
                onChange={(event) => setDraft({ ...draft, eligibleEndpoints: event.target.value })}
                required
                rows={3}
              />
            </label>
            <label className="span-2">
              Allowed regions <span className="label-hint">empty adds no policy region restriction</span>
              <textarea
                value={draft.allowedRegions}
                onChange={(event) => setDraft({ ...draft, allowedRegions: event.target.value })}
                rows={2}
              />
            </label>
          </div>

          <div className="subsection-heading">
            <h4>Data-class endpoint rules</h4>
            <p className="muted small">
              Disabled classes inherit eligible endpoints. Enable an override to store
            an explicit list; endpoint capability checks still apply.
            </p>
          </div>
          <div className="data-class-grid">
            {DATA_CLASSES.map((dataClass) => {
              const rule = draft.dataClassRules[dataClass];
              return (
                <div className="data-class-rule" key={dataClass}>
                  <label className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={rule.enabled}
                      onChange={(event) =>
                        setDraft({
                          ...draft,
                          dataClassRules: {
                            ...draft.dataClassRules,
                            [dataClass]: { ...rule, enabled: event.target.checked },
                          },
                        })
                      }
                    />
                    <strong>{dataClass}</strong> override
                  </label>
                  <label>
                    Endpoint IDs
                    <textarea
                      value={rule.endpoints}
                      disabled={!rule.enabled}
                      onChange={(event) =>
                        setDraft({
                          ...draft,
                          dataClassRules: {
                            ...draft.dataClassRules,
                            [dataClass]: { ...rule, endpoints: event.target.value },
                          },
                        })
                      }
                      rows={3}
                    />
                  </label>
                </div>
              );
            })}
          </div>
        </fieldset>

        <fieldset disabled={busy !== null}>
          <legend>Quality floors and deadline behavior</legend>
          <div className="form-grid">
            <label>
              Default quality floor (0–1)
              <input
                type="number"
                min="0"
                max="1"
                step="0.01"
                value={draft.defaultQualityFloor}
                onChange={(event) => setDraft({ ...draft, defaultQualityFloor: event.target.value })}
                required
              />
            </label>
            <label className="checkbox-label align-end">
              <input
                type="checkbox"
                checked={draft.failFastOnDeadline}
                onChange={(event) => setDraft({ ...draft, failFastOnDeadline: event.target.checked })}
              />
              Fail fast when no endpoint fits the deadline
            </label>
          </div>
          <div className="subsection-heading">
            <h4>Task-specific quality floors</h4>
            <button
              type="button"
              className="button secondary small-button"
              onClick={() =>
                setDraft({
                  ...draft,
                  qualityFloors: [...draft.qualityFloors, { taskType: "", floor: "0" }],
                })
              }
            >
              Add floor
            </button>
          </div>
          {draft.qualityFloors.length === 0 ? (
            <p className="state compact">No task-specific floors; the default floor applies.</p>
          ) : (
            <div className="quality-floor-list">
              {draft.qualityFloors.map((row, index) => (
                <div className="quality-floor-row" key={index}>
                  <label>
                    Task type
                    <input
                      value={row.taskType}
                      onChange={(event) =>
                        setDraft({
                          ...draft,
                          qualityFloors: draft.qualityFloors.map((item, itemIndex) =>
                            itemIndex === index ? { ...item, taskType: event.target.value } : item,
                          ),
                        })
                      }
                      required
                    />
                  </label>
                  <label>
                    Floor (0–1)
                    <input
                      type="number"
                      min="0"
                      max="1"
                      step="0.01"
                      value={row.floor}
                      onChange={(event) =>
                        setDraft({
                          ...draft,
                          qualityFloors: draft.qualityFloors.map((item, itemIndex) =>
                            itemIndex === index ? { ...item, floor: event.target.value } : item,
                          ),
                        })
                      }
                      required
                    />
                  </label>
                  <button
                    type="button"
                    className="button danger secondary small-button"
                    onClick={() =>
                      setDraft({
                        ...draft,
                        qualityFloors: draft.qualityFloors.filter((_, itemIndex) => itemIndex !== index),
                      })
                    }
                  >
                    Remove
                  </button>
                </div>
              ))}
            </div>
          )}
        </fieldset>

        <fieldset disabled={busy !== null}>
          <legend>Budget and attempt limits</legend>
          <div className="form-grid three-columns">
            <label>
              Budget reference
              <input
                value={draft.budgetReference}
                onChange={(event) => setDraft({ ...draft, budgetReference: event.target.value })}
                placeholder="Optional ledger reference"
              />
            </label>
            <label>
              Maximum input tokens
              <input
                type="number"
                min="1"
                step="1"
                value={draft.maxInputTokens}
                onChange={(event) => setDraft({ ...draft, maxInputTokens: event.target.value })}
                required
              />
            </label>
            <label>
              Maximum output tokens
              <input
                type="number"
                min="1"
                step="1"
                value={draft.maxOutputTokens}
                onChange={(event) => setDraft({ ...draft, maxOutputTokens: event.target.value })}
                required
              />
            </label>
            <label>
              Retry budget
              <select
                value={draft.retryBudget}
                onChange={(event) => setDraft({ ...draft, retryBudget: event.target.value })}
              >
                <option value="0">0 — no retry</option>
                <option value="1">1 — one eligible pre-stream retry</option>
              </select>
            </label>
          </div>
        </fieldset>

        <fieldset disabled={busy !== null}>
          <legend>Exact-match cache</legend>
          <div className="form-grid three-columns">
            <label className="checkbox-label align-end">
              <input
                type="checkbox"
                checked={draft.cacheEnabled}
                onChange={(event) => setDraft({ ...draft, cacheEnabled: event.target.checked })}
              />
              Enable exact-match cache
            </label>
            <label>
              TTL seconds
              <input
                type="number"
                min="1"
                max="86400"
                step="1"
                value={draft.cacheTtlSeconds}
                onChange={(event) => setDraft({ ...draft, cacheTtlSeconds: event.target.value })}
                required
              />
            </label>
            <label>
              Data version
              <input
                value={draft.cacheDataVersion}
                onChange={(event) => setDraft({ ...draft, cacheDataVersion: event.target.value })}
                required
                maxLength={128}
              />
            </label>
            <label className="checkbox-label align-end">
              <input
                type="checkbox"
                checked={draft.cacheDeterministicOnly}
                onChange={(event) =>
                  setDraft({ ...draft, cacheDeterministicOnly: event.target.checked })
                }
              />
              Deterministic requests only
            </label>
          </div>
        </fieldset>

        <div className="form-actions">
          <button type="submit" className="button" disabled={busy !== null}>
            {busy === "save" ? "Saving…" : "Save as new revision"}
          </button>
          <span className="muted small">
            Submits document + latest base_revision; cohort, activation, and deployment version stay unset.
          </span>
        </div>
      </form>

      <div className="mutation-grid">
        <form className="mutation-card" onSubmit={publish}>
          <h4>Publish stored revision to a cohort</h4>
          <p className="muted small">
            Activates r{revision.revision} explicitly. Unsaved editor changes are not included.
          </p>
          <label>
            Cohort percent (0–100)
            <input
              type="number"
              min="0"
              max="100"
              step="1"
              value={cohortPercent}
              onChange={(event) => setCohortPercent(event.target.value)}
              disabled={busy !== null}
              required
            />
          </label>
          <button
            type="submit"
            className={`button ${isFullTraffic ? "danger" : "secondary"}`}
            disabled={busy !== null}
          >
            {busy === "publish"
              ? "Publishing…"
              : isFullTraffic
                ? `Activate r${revision.revision} for all traffic`
                : `Publish r${revision.revision}`}
          </button>
        </form>

        <form className="mutation-card" onSubmit={rollback}>
          <h4>Rollback to an earlier revision</h4>
          <p className="muted small">
            New requests use the activated revision; in-flight requests remain pinned
            to the revision recorded at admission.
          </p>
          {rollbackRevisions.length > 0 ? (
            <>
              <label>
                Revision to activate
                <select
                  value={selectedRollbackTarget}
                  onChange={(event) => setRollbackTarget(event.target.value)}
                  disabled={busy !== null}
                  required
                >
                  {rollbackRevisions.map((item) => (
                    <option key={item.revision} value={item.revision}>
                      r{item.revision}
                    </option>
                  ))}
                </select>
              </label>
              <button type="submit" className="button danger secondary" disabled={busy !== null}>
                {busy === "rollback" ? "Rolling back…" : "Review rollback"}
              </button>
            </>
          ) : (
            <p className="state compact">No earlier stored revision is available.</p>
          )}
        </form>
      </div>

      {confirmation ? (
        <div className="mutation-confirmation" role="alert" aria-live="assertive">
          <div>
            <h4>
              {confirmation.kind === "publish"
                ? `Activate r${confirmation.target} for all traffic?`
                : `Roll back ${name} to r${confirmation.target}?`}
            </h4>
            <p>
              {confirmation.kind === "publish"
                ? confirmation.target === currentRevision.revision
                  ? `New requests for ${name} will continue to use current r${currentRevision.revision} at 100% cohort.`
                  : `New requests for ${name} will use r${confirmation.target} at 100% cohort instead of current r${currentRevision.revision}.`
                : `New requests for ${name} will use r${confirmation.target} instead of current r${currentRevision.revision}.`}{" "}
              In-flight requests remain pinned to their admitted revision.
            </p>
          </div>
          <div className="confirmation-actions">
            <button
              type="button"
              className="button secondary"
              autoFocus
              onClick={() => setConfirmation(null)}
              disabled={busy !== null}
            >
              Cancel
            </button>
            <button
              type="button"
              className="button danger"
              onClick={() => void confirmMutation()}
              disabled={busy !== null}
            >
              {confirmation.kind === "publish" ? "Confirm full activation" : "Confirm rollback"}
            </button>
          </div>
        </div>
      ) : null}
    </section>
  );
}
