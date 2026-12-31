// @vitest-environment jsdom

import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PoliciesPanel from "./PoliciesPanel";
import { consoleApi } from "@/lib/api-client";
import type { Policy } from "@/lib/types";
import { makePolicy, makeRevision } from "@/test/factories";

vi.mock("@/lib/api-client", () => ({
  consoleApi: {
    updatePolicy: vi.fn(),
    rollbackPolicy: vi.fn(),
  },
}));

const updatePolicy = vi.mocked(consoleApi.updatePolicy);
const rollbackPolicy = vi.mocked(consoleApi.rollbackPolicy);

beforeEach(() => {
  updatePolicy.mockResolvedValue({ revision: 3, correlation_id: "corr-123" });
  rollbackPolicy.mockResolvedValue({ revision: 1, correlation_id: "corr-rollback" });
});

afterEach(cleanup);
afterEach(() => {
  vi.resetAllMocks();
});

function renderPanel(
  policies: Policy[],
  options: { error?: string | null; onRefresh?: () => Promise<boolean> } = {},
) {
  const onRefresh = options.onRefresh ?? vi.fn(async () => true);
  const props = {
    policies,
    loading: false,
    error: options.error ?? null,
    onRefresh,
  };
  const view = render(<PoliciesPanel {...props} />);
  return { ...view, props, onRefresh, user: userEvent.setup() };
}

async function renderPanelWithNotice(policies: Policy[]) {
  updatePolicy.mockResolvedValue({ correlation_id: "corr-notice" });
  const view = renderPanel(policies);
  await view.user.click(screen.getByRole("button", { name: "Save as new revision" }));
  const notice = await screen.findByRole("status");
  expect(notice.textContent).toContain("Correlation ID: corr-notice.");
  return view;
}

describe("PoliciesPanel mutation receipts and selection", () => {
  it("selects the revision returned by a mutation after refreshed policies arrive", async () => {
    const current = makeRevision({ revision: 2, is_current: true });
    const inspected = makeRevision({ revision: 1, is_current: false });
    const returned = makeRevision({ revision: 3, is_current: false, cohort_percent: 0 });
    const onRefresh = vi.fn(async () => true);
    const { props, rerender, user } = renderPanel([makePolicy([current, inspected])], { onRefresh });
    await user.selectOptions(screen.getByRole("combobox", { name: "Editing revision" }), "1");

    await user.click(screen.getByRole("button", { name: "Save as new revision" }));
    await screen.findByRole("status");
    expect(onRefresh).toHaveBeenCalledTimes(1);

    rerender(
      <PoliciesPanel {...props} policies={[makePolicy([returned, current, inspected])]} />,
    );

    const revisionSelect = screen.getByRole("combobox", { name: "Editing revision" });
    expect((revisionSelect as HTMLSelectElement).value).toBe("3");
    expect(screen.getByText(/Editing stored r3\./)).not.toBeNull();
  });

  it("keeps the success and correlation receipt across the returned-revision remount", async () => {
    const current = makeRevision({ revision: 2, is_current: true });
    const inspected = makeRevision({ revision: 1, is_current: false });
    const returned = makeRevision({ revision: 3, is_current: false, cohort_percent: 0 });
    const { props, rerender, user } = renderPanel([makePolicy([current, inspected])]);
    await user.selectOptions(screen.getByRole("combobox", { name: "Editing revision" }), "1");

    await user.click(screen.getByRole("button", { name: "Save as new revision" }));
    expect((await screen.findByRole("status")).textContent).toBe(
      "Revision save accepted by the gateway. Returned revision: 3. " +
        "Correlation ID: corr-123. Policy list refreshed.",
    );

    rerender(
      <PoliciesPanel {...props} policies={[makePolicy([returned, current, inspected])]} />,
    );

    expect((screen.getByRole("combobox", { name: "Editing revision" }) as HTMLSelectElement).value).toBe("3");
    expect(screen.getByRole("status").textContent).toBe(
      "Revision save accepted by the gateway. Returned revision: 3. " +
        "Correlation ID: corr-123. Policy list refreshed.",
    );
  });

  it("keeps the correlation and refresh-failure receipt across the returned-revision remount", async () => {
    const current = makeRevision({ revision: 2, is_current: true });
    const inspected = makeRevision({ revision: 1, is_current: false });
    const returned = makeRevision({ revision: 3, is_current: false, cohort_percent: 0 });
    const onRefresh = vi.fn(async () => false);
    const { props, rerender, user } = renderPanel([makePolicy([current, inspected])], {
      error: "Policy list refresh failed.",
      onRefresh,
    });
    updatePolicy.mockResolvedValue({ revision: 3, correlation_id: "corr-refresh" });
    await user.selectOptions(screen.getByRole("combobox", { name: "Editing revision" }), "1");

    await user.click(screen.getByRole("button", { name: "Save as new revision" }));
    expect((await screen.findByRole("status")).textContent).toBe(
      "Revision save accepted by the gateway. Returned revision: 3. " +
        "Correlation ID: corr-refresh. The policy list refresh failed; see the panel error.",
    );

    rerender(
      <PoliciesPanel {...props} policies={[makePolicy([returned, current, inspected])]} />,
    );

    expect((screen.getByRole("combobox", { name: "Editing revision" }) as HTMLSelectElement).value).toBe("3");
    expect(screen.getByRole("alert").textContent).toBe("Policy list refresh failed.");
    expect(screen.getByRole("status").textContent).toBe(
      "Revision save accepted by the gateway. Returned revision: 3. " +
        "Correlation ID: corr-refresh. The policy list refresh failed; see the panel error.",
    );
  });

  it("clears a stale mutation notice when the policy selection changes", async () => {
    const alpha = makePolicy([
      makeRevision({ name: "alpha", revision: 1, is_current: true }),
    ]);
    const beta = makePolicy([
      makeRevision({ name: "beta", revision: 1, is_current: true }),
    ]);
    const { user } = await renderPanelWithNotice([alpha, beta]);

    await user.selectOptions(screen.getByRole("combobox", { name: "Policy" }), "beta");

    expect(screen.queryByRole("status")).toBeNull();
    expect((screen.getByRole("combobox", { name: "Policy" }) as HTMLSelectElement).value).toBe("beta");
  });

  it("clears a stale mutation notice when the editing revision changes", async () => {
    const current = makeRevision({ revision: 2, is_current: true });
    const previous = makeRevision({ revision: 1, is_current: false });
    const { user } = await renderPanelWithNotice([makePolicy([current, previous])]);

    await user.selectOptions(screen.getByRole("combobox", { name: "Editing revision" }), "1");

    expect(screen.queryByRole("status")).toBeNull();
    expect((screen.getByRole("combobox", { name: "Editing revision" }) as HTMLSelectElement).value).toBe("1");
  });

  it("clears a stale mutation notice when history selects another revision", async () => {
    const current = makeRevision({ revision: 2, is_current: true });
    const previous = makeRevision({ revision: 1, is_current: false });
    const { user } = await renderPanelWithNotice([makePolicy([current, previous])]);
    const history = screen.getByRole("region", { name: "Stored policy revision history" });
    const previousRow = within(history).getByRole("row", { name: /r1/ });

    await user.click(within(previousRow).getByRole("button", { name: "Inspect / edit" }));

    expect(screen.queryByRole("status")).toBeNull();
    expect((screen.getByRole("combobox", { name: "Editing revision" }) as HTMLSelectElement).value).toBe("1");
  });
});
