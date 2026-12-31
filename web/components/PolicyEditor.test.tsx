// @vitest-environment jsdom

import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PolicyEditor from "./PolicyEditor";
import { consoleApi } from "@/lib/api-client";
import type { PolicyRevision } from "@/lib/types";
import { makePolicyDocument, makeRevision } from "@/test/factories";

vi.mock("@/lib/api-client", () => ({
  consoleApi: {
    updatePolicy: vi.fn(),
    rollbackPolicy: vi.fn(),
  },
}));

const updatePolicy = vi.mocked(consoleApi.updatePolicy);
const rollbackPolicy = vi.mocked(consoleApi.rollbackPolicy);

beforeEach(() => {
  updatePolicy.mockResolvedValue({ revision: 6, correlation_id: "corr-save" });
  rollbackPolicy.mockResolvedValue({ revision: 2, correlation_id: "corr-rollback" });
});

afterEach(cleanup);
afterEach(() => {
  vi.resetAllMocks();
});

function renderEditor({
  name = "faq-public",
  revision,
  revisions,
}: {
  name?: string;
  revision: PolicyRevision;
  revisions: PolicyRevision[];
}) {
  const onChanged = vi.fn(async (_returnedRevision?: number) => true);
  const onNotice = vi.fn((_notice: string | null) => {});
  const props = { name, revision, revisions, onChanged, onNotice };
  const view = render(<PolicyEditor {...props} />);
  return { ...view, props, onChanged, onNotice, user: userEvent.setup() };
}

describe("PolicyEditor mutation safety", () => {
  it("saves the draft against the latest revision without deployment fields", async () => {
    const storedDocument = makePolicyDocument({ budget_period: "monthly" });
    const inspected = makeRevision({
      revision: 2,
      document: storedDocument,
      is_current: false,
      deployment_version: 4,
    });
    const current = makeRevision({ revision: 5, is_current: true, deployment_version: 4 });
    const other = makeRevision({ revision: 4, is_current: false, deployment_version: 4 });
    const { onNotice, user } = renderEditor({
      revision: inspected,
      revisions: [inspected, other, current],
    });

    const budgetPeriod = screen.getByRole("textbox", { name: "Budget period" });
    await user.clear(budgetPeriod);
    await user.type(budgetPeriod, "weekly");
    await user.click(screen.getByRole("button", { name: "Save as new revision" }));

    await waitFor(() =>
      expect(onNotice).toHaveBeenCalledWith(expect.stringContaining("Revision save accepted")),
    );
    expect(updatePolicy).toHaveBeenCalledTimes(1);
    expect(updatePolicy).toHaveBeenCalledWith("faq-public", {
      document: { ...storedDocument, budget_period: "weekly" },
      base_revision: 5,
      cohort_percent: null,
      activate_revision: null,
    });
    expect(updatePolicy.mock.calls[0][1]).not.toHaveProperty("base_deployment_version");
  });

  it("confirms full publish once with the stored document and latest deployment token", async () => {
    const storedDocument = makePolicyDocument({
      task_type: "stored-task",
      budget_period: "monthly",
    });
    const current = makeRevision({
      revision: 5,
      is_current: true,
      deployment_version: 9,
    });
    const inspected = makeRevision({
      revision: 4,
      document: storedDocument,
      cohort_percent: 100,
      is_current: false,
      deployment_version: 4,
    });
    const older = makeRevision({ revision: 3, is_current: false, deployment_version: 4 });
    const { onNotice, user } = renderEditor({
      revision: inspected,
      revisions: [current, inspected, older],
    });

    const budgetPeriod = screen.getByRole("textbox", { name: "Budget period" });
    await user.clear(budgetPeriod);
    await user.type(budgetPeriod, "unsaved-draft");
    await user.click(screen.getByRole("button", { name: "Activate r4 for all traffic" }));

    expect(
      screen.getByRole("heading", { name: "Activate r4 for all traffic?" }),
    ).not.toBeNull();
    expect(updatePolicy).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Confirm full activation" }));

    await waitFor(() =>
      expect(onNotice).toHaveBeenCalledWith(expect.stringContaining("Cohort publish accepted")),
    );
    expect(updatePolicy).toHaveBeenCalledTimes(1);
    expect(updatePolicy).toHaveBeenCalledWith("faq-public", {
      document: storedDocument,
      base_revision: 5,
      base_deployment_version: 9,
      cohort_percent: 100,
      activate_revision: 4,
    });
  });

  it("focuses Cancel for full publish confirmation and cancel sends nothing", async () => {
    const current = makeRevision({ revision: 1, cohort_percent: 100, is_current: true });
    const { user } = renderEditor({ revision: current, revisions: [current] });

    await user.click(screen.getByRole("button", { name: "Activate r1 for all traffic" }));

    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(document.activeElement).toBe(cancel);
    await user.click(cancel);

    expect(screen.queryByRole("button", { name: "Confirm full activation" })).toBeNull();
    expect(updatePolicy).not.toHaveBeenCalled();
    expect(rollbackPolicy).not.toHaveBeenCalled();
  });

  it("derives rollback candidates from the current revision rather than the inspected revision", () => {
    const inspected = makeRevision({ revision: 5, is_current: false, cohort_percent: 0 });
    const newerDraft = makeRevision({ revision: 4, is_current: false, cohort_percent: 0 });
    const current = makeRevision({ revision: 3, is_current: true });
    const previous = makeRevision({ revision: 2, is_current: false });
    const oldest = makeRevision({ revision: 1, is_current: false });
    renderEditor({
      revision: inspected,
      revisions: [inspected, newerDraft, current, previous, oldest],
    });

    const select = screen.getByRole("combobox", { name: "Revision to activate" });
    const options = within(select).getAllByRole("option");

    expect(options.map((option) => option.textContent)).toEqual(["r2", "r1"]);
    expect(options.map((option) => option.getAttribute("value"))).toEqual(["2", "1"]);
  });

  it("confirms rollback once against the current revision and deployment token", async () => {
    const inspected = makeRevision({
      revision: 5,
      is_current: false,
      cohort_percent: 0,
      deployment_version: 7,
    });
    const newerDraft = makeRevision({
      revision: 4,
      is_current: false,
      cohort_percent: 0,
      deployment_version: 7,
    });
    const current = makeRevision({ revision: 3, is_current: true, deployment_version: 7 });
    const previous = makeRevision({ revision: 2, is_current: false, deployment_version: 7 });
    const oldest = makeRevision({ revision: 1, is_current: false, deployment_version: 7 });
    const { onNotice, user } = renderEditor({
      revision: inspected,
      revisions: [inspected, newerDraft, current, previous, oldest],
    });

    await user.click(screen.getByRole("button", { name: "Review rollback" }));

    expect(screen.getByRole("heading", { name: "Roll back faq-public to r2?" })).not.toBeNull();
    expect(rollbackPolicy).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Confirm rollback" }));

    await waitFor(() =>
      expect(onNotice).toHaveBeenCalledWith(expect.stringContaining("Rollback accepted")),
    );
    expect(rollbackPolicy).toHaveBeenCalledTimes(1);
    expect(rollbackPolicy).toHaveBeenCalledWith("faq-public", {
      activate_revision: 2,
      base_revision: 3,
      base_deployment_version: 7,
    });
  });

  it("focuses Cancel for rollback confirmation and cancel sends nothing", async () => {
    const current = makeRevision({ revision: 2, is_current: true });
    const previous = makeRevision({ revision: 1, is_current: false });
    const { user } = renderEditor({ revision: current, revisions: [current, previous] });

    await user.click(screen.getByRole("button", { name: "Review rollback" }));

    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(document.activeElement).toBe(cancel);
    await user.click(cancel);

    expect(screen.queryByRole("button", { name: "Confirm rollback" })).toBeNull();
    expect(updatePolicy).not.toHaveBeenCalled();
    expect(rollbackPolicy).not.toHaveBeenCalled();
  });

  it.fails("PRODUCT-014: rejects a selected rollback target that becomes stale instead of replacing it", async () => {
    const inspected = makeRevision({ revision: 4, is_current: true });
    const newer = makeRevision({ revision: 3, is_current: false });
    const target = makeRevision({ revision: 2, is_current: false });
    const oldest = makeRevision({ revision: 1, is_current: false });
    const { props, rerender, user } = renderEditor({
      revision: inspected,
      revisions: [inspected, newer, target, oldest],
    });
    await user.selectOptions(screen.getByRole("combobox", { name: "Revision to activate" }), "2");

    const advancedInspected = { ...inspected, is_current: false };
    const advancedTarget = { ...target, is_current: true };
    rerender(
      <PolicyEditor
        {...props}
        revision={advancedInspected}
        revisions={[advancedInspected, newer, advancedTarget, oldest]}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Review rollback" }));

    expect(screen.getByRole("alert").textContent).toContain(
      "Choose an earlier stored revision to activate.",
    );
    expect(screen.queryByRole("button", { name: "Confirm rollback" })).toBeNull();
    expect(rollbackPolicy).not.toHaveBeenCalled();
  });

  it.fails("PRODUCT-015: sends nothing when a confirmed rollback target becomes invalid before confirmation", async () => {
    const inspected = makeRevision({ revision: 3, is_current: true });
    const target = makeRevision({ revision: 2, is_current: false });
    const oldest = makeRevision({ revision: 1, is_current: false });
    const { props, rerender, user } = renderEditor({
      revision: inspected,
      revisions: [inspected, target, oldest],
    });
    await user.click(screen.getByRole("button", { name: "Review rollback" }));
    expect(screen.getByRole("heading", { name: "Roll back faq-public to r2?" })).not.toBeNull();

    const advancedInspected = { ...inspected, is_current: false };
    const advancedTarget = { ...target, is_current: true };
    rerender(
      <PolicyEditor
        {...props}
        revision={advancedInspected}
        revisions={[advancedInspected, advancedTarget, oldest]}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Confirm rollback" }));

    expect(rollbackPolicy).not.toHaveBeenCalled();
    expect(updatePolicy).not.toHaveBeenCalled();
  });
});
