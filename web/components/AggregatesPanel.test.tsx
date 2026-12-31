// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import AggregatesPanel from "./AggregatesPanel";
import { makeAggregateRow } from "@/test/factories";

afterEach(cleanup);

const aggregateRegion = "Tenant aggregate metrics; scroll horizontally for more columns";

describe("AggregatesPanel", () => {
  it("distinguishes initial loading from the empty state", () => {
    render(<AggregatesPanel rows={[]} loading error={null} onRefresh={vi.fn()} />);

    expect(screen.getByRole("status").textContent).toBe("Loading tenant aggregates…");
    expect(
      (screen.getByRole("button", { name: "Refreshing…" }) as HTMLButtonElement).disabled,
    ).toBe(true);
    expect(screen.queryByText("No aggregate rows returned.")).toBeNull();
    expect(screen.queryByRole("region", { name: aggregateRegion })).toBeNull();
  });

  it("shows an error instead of the empty state when no rows are available", () => {
    render(
      <AggregatesPanel
        rows={[]}
        loading={false}
        error="Aggregates unavailable."
        onRefresh={vi.fn()}
      />,
    );

    expect(screen.getByRole("alert").textContent).toBe("Aggregates unavailable.");
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByText("No aggregate rows returned.")).toBeNull();
    expect(
      (screen.getByRole("button", { name: "Refresh" }) as HTMLButtonElement).disabled,
    ).toBe(false);
  });

  it("shows the empty state only after a successful empty response", () => {
    render(<AggregatesPanel rows={[]} loading={false} error={null} onRefresh={vi.fn()} />);

    expect(screen.getByText("No aggregate rows returned.")).toBeTruthy();
    expect(
      screen.getByText("The gateway has no tenant rows to display for this query."),
    ).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("keeps existing rows visible and marks their region busy during refresh", async () => {
    const user = userEvent.setup();
    const onRefresh = vi.fn();
    const rows = [makeAggregateRow({ tenant_id: "tenant-refresh" })];
    const { rerender } = render(
      <AggregatesPanel rows={rows} loading={false} error={null} onRefresh={onRefresh} />,
    );

    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);

    rerender(<AggregatesPanel rows={rows} loading error={null} onRefresh={onRefresh} />);

    const region = screen.getByRole("region", { name: aggregateRegion });
    expect(region.getAttribute("aria-busy")).toBe("true");
    expect(within(region).getByText("tenant-refresh")).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
    expect(
      (screen.getByRole("button", { name: "Refreshing…" }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it("keeps existing rows visible when a refresh reports an error", () => {
    render(
      <AggregatesPanel
        rows={[makeAggregateRow({ tenant_id: "tenant-stale" })]}
        loading={false}
        error="Refresh failed; showing the previous rows."
        onRefresh={vi.fn()}
      />,
    );

    expect(screen.getByRole("alert").textContent).toBe(
      "Refresh failed; showing the previous rows.",
    );
    expect(
      within(screen.getByRole("region", { name: aggregateRegion })).getByText("tenant-stale"),
    ).toBeTruthy();
    expect(screen.queryByText("No aggregate rows returned.")).toBeNull();
  });

  it("renders gateway-reported metrics without conflating held and settled spend", () => {
    const row = makeAggregateRow({
      tenant_id: "tenant-acme",
      period: "2026-12",
      requests: 12_345,
      errors: 23,
      cache_hits: 8_000,
      cache_misses: 4_000,
      cache_bypassed: 300,
      cache_not_attempted: 45,
      ttft_avg_ms: 100,
      ttft_p50_ms: 90,
      ttft_p95_ms: 180,
      latency_avg_ms: 500,
      latency_p50_ms: 450,
      latency_p95_ms: 900,
      settled_usd: "1234.5",
      held_usd: "0.25",
    });
    render(<AggregatesPanel rows={[row]} loading={false} error={null} onRefresh={vi.fn()} />);

    const region = screen.getByRole("region", { name: aggregateRegion });
    const dataRow = within(region).getByRole("row", { name: /tenant-acme/ });
    expect(within(dataRow).getByText("2026-12")).toBeTruthy();
    expect(within(dataRow).getByText("12,345")).toBeTruthy();
    expect(within(dataRow).getByText("23")).toBeTruthy();
    expect(within(dataRow).getByText("Hit 8,000")).toBeTruthy();
    expect(within(dataRow).getByText("Miss 4,000")).toBeTruthy();
    expect(within(dataRow).getByText("Bypassed 300")).toBeTruthy();
    expect(within(dataRow).getByText("Not attempted 45")).toBeTruthy();
    expect(within(dataRow).getByText("Avg 100")).toBeTruthy();
    expect(within(dataRow).getByText("p95 180")).toBeTruthy();
    expect(within(dataRow).getByText("Avg 500")).toBeTruthy();
    expect(within(dataRow).getByText("p95 900")).toBeTruthy();
    expect(within(dataRow).getByText("Settled $1,234.50")).toBeTruthy();
    expect(within(dataRow).getByText("Held $0.25")).toBeTruthy();
    expect(screen.getByText(/held amounts are not settled spend/)).toBeTruthy();
  });
});
