// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import PolicyDiff from "./PolicyDiff";
import { makePolicyDocument, makeRevision } from "@/test/factories";

afterEach(cleanup);

describe("PolicyDiff", () => {
  it("reports nested and array changes at their document field paths", () => {
    const before = makePolicyDocument();
    const after = makePolicyDocument({
      eligible_endpoints: ["low-cost-a", "premium-b"],
      quality_floors: { general: 0.8 },
      cache: { ...before.cache, ttl_seconds: 600 },
    });
    const revisions = [
      makeRevision({ revision: 2, document: after, is_current: true }),
      makeRevision({ revision: 1, document: before, is_current: false }),
    ];
    render(<PolicyDiff revisions={revisions} selectedRevision={2} />);

    const region = screen.getByRole("region", {
      name: "Policy document diff from r1 to r2",
    });
    const ttlRow = within(region).getByText("cache.ttl_seconds").closest("tr");
    const floorRow = within(region).getByText("quality_floors.general").closest("tr");
    const endpointsRow = within(region).getByText("eligible_endpoints").closest("tr");

    expect(ttlRow).not.toBeNull();
    expect(within(ttlRow as HTMLTableRowElement).getByText("300")).toBeTruthy();
    expect(within(ttlRow as HTMLTableRowElement).getByText("600")).toBeTruthy();
    expect(floorRow).not.toBeNull();
    expect(within(floorRow as HTMLTableRowElement).getByText("0.5")).toBeTruthy();
    expect(within(floorRow as HTMLTableRowElement).getByText("0.8")).toBeTruthy();
    expect(endpointsRow).not.toBeNull();
    expect(
      within(endpointsRow as HTMLTableRowElement).getByText('["low-cost-a"]'),
    ).toBeTruthy();
    expect(
      within(endpointsRow as HTMLTableRowElement).getByText('["low-cost-a","premium-b"]'),
    ).toBeTruthy();
  });

  it("shows an identical-document state instead of an empty diff table", () => {
    const revisions = [
      makeRevision({ revision: 2, document: makePolicyDocument(), is_current: true }),
      makeRevision({ revision: 1, document: makePolicyDocument(), is_current: false }),
    ];
    render(<PolicyDiff revisions={revisions} selectedRevision={2} />);

    expect(screen.getByText("These revisions have identical policy documents.")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
    expect(
      screen.queryByRole("region", { name: "Policy document diff from r1 to r2" }),
    ).toBeNull();
    expect((screen.getByRole("combobox", { name: /From revision/ }) as HTMLSelectElement).value).toBe("1");
    expect((screen.getByRole("combobox", { name: /To revision/ }) as HTMLSelectElement).value).toBe("2");
  });

  it("explains when only one stored revision is available", () => {
    render(
      <PolicyDiff revisions={[makeRevision({ revision: 1 })]} selectedRevision={1} />,
    );

    expect(screen.getByRole("region", { name: "Revision diff" })).toBeTruthy();
    expect(
      screen.getByText("Only one stored revision is available; there is no cross-revision diff."),
    ).toBeTruthy();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("keeps selectors, compared values, and the accessible region name coherent", async () => {
    const user = userEvent.setup();
    const before = makePolicyDocument({ default_quality_floor: 0.5 });
    const after = makePolicyDocument({ default_quality_floor: 0.9 });
    const revisions = [
      makeRevision({ revision: 2, document: after, is_current: true }),
      makeRevision({ revision: 1, document: before, is_current: false }),
    ];
    render(<PolicyDiff revisions={revisions} selectedRevision={2} />);

    const from = screen.getByRole("combobox", { name: /From revision/ }) as HTMLSelectElement;
    const to = screen.getByRole("combobox", { name: /To revision/ }) as HTMLSelectElement;
    expect(from.value).toBe("1");
    expect(to.value).toBe("2");

    await user.selectOptions(from, "2");
    await user.selectOptions(to, "1");

    const region = screen.getByRole("region", {
      name: "Policy document diff from r2 to r1",
    });
    const floorRow = within(region).getByText("default_quality_floor").closest("tr");
    expect(floorRow).not.toBeNull();
    expect(within(floorRow as HTMLTableRowElement).getByText("0.9")).toBeTruthy();
    expect(within(floorRow as HTMLTableRowElement).getByText("0.5")).toBeTruthy();
    expect(within(region).getByRole("columnheader", { name: "r2" })).toBeTruthy();
    expect(within(region).getByRole("columnheader", { name: "r1" })).toBeTruthy();

    await user.selectOptions(to, "2");

    expect(from.value).toBe("2");
    expect(to.value).toBe("2");
    expect(screen.getByText("These revisions have identical policy documents.")).toBeTruthy();
    expect(
      screen.queryByRole("region", { name: "Policy document diff from r2 to r1" }),
    ).toBeNull();
  });
});
