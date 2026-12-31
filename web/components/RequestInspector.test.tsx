// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RequestInspector from "./RequestInspector";
import { consoleApi } from "@/lib/api-client";
import { ConsoleApiError } from "@/lib/errors";
import { makeAttempt, makeRequestRecord } from "@/test/factories";

vi.mock("@/lib/api-client", () => ({
  consoleApi: { getRequest: vi.fn() },
}));

const getRequest = vi.mocked(consoleApi.getRequest);

beforeEach(() => {
  getRequest.mockReset();
});

afterEach(cleanup);

describe("RequestInspector", () => {
  it("disables inspection for blank and whitespace-only request IDs", async () => {
    const user = userEvent.setup();
    render(<RequestInspector />);

    const input = screen.getByLabelText("Request ID") as HTMLInputElement;
    const button = screen.getByRole("button", { name: "Inspect request" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);

    await user.type(input, "   ");

    expect(button.disabled).toBe(true);
    await user.click(button);
    expect(getRequest).not.toHaveBeenCalled();
  });

  it("trims the request ID before calling the inspection API", async () => {
    const user = userEvent.setup();
    getRequest.mockResolvedValue(makeRequestRecord({ id: "req_trimmed" }));
    render(<RequestInspector />);

    await user.type(screen.getByLabelText("Request ID"), "  req_trimmed  ");
    await user.click(screen.getByRole("button", { name: "Inspect request" }));

    await waitFor(() => expect(getRequest).toHaveBeenCalledWith("req_trimmed"));
    expect(await screen.findByRole("heading", { name: "req_trimmed" })).toBeTruthy();
  });

  it("shows a loading state and disables inspection until the request settles", async () => {
    const user = userEvent.setup();
    getRequest.mockResolvedValue(makeRequestRecord({ id: "req_loading" }));
    render(<RequestInspector />);

    await user.type(screen.getByLabelText("Request ID"), "req_loading");
    fireEvent.click(screen.getByRole("button", { name: "Inspect request" }));

    expect(screen.getByRole("status").textContent).toBe("Loading stored request record…");
    expect(
      (screen.getByRole("button", { name: "Loading…" }) as HTMLButtonElement).disabled,
    ).toBe(true);
    expect(
      screen.getByRole("region", { name: "Owner request inspector" }).getAttribute("aria-busy"),
    ).toBe("true");

    expect(await screen.findByRole("heading", { name: "req_loading" })).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
    expect(
      screen.getByRole("region", { name: "Owner request inspector" }).getAttribute("aria-busy"),
    ).toBe("false");
  });

  it("shows the API error and correlation ID without displaying a record", async () => {
    const user = userEvent.setup();
    getRequest.mockRejectedValue(
      new ConsoleApiError("Inspection denied.", { correlationId: "corr_denied" }),
    );
    render(<RequestInspector />);

    await user.type(screen.getByLabelText("Request ID"), "req_denied");
    await user.click(screen.getByRole("button", { name: "Inspect request" }));

    expect((await screen.findByRole("alert")).textContent).toBe(
      "Inspection denied. Correlation ID: corr_denied.",
    );
    expect(screen.queryByRole("heading", { name: "req_denied" })).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("renders the stored status, route, exclusions, cache, and attempt evidence", async () => {
    const user = userEvent.setup();
    const payload = makeRequestRecord({
      id: "req_evidence",
      correlation_id: "corr_evidence",
      status: "succeeded",
      route: { endpoint: "endpoint-a", model: "model-a" },
      selected_reason: "lowest_price",
      eligible: ["endpoint-a", "endpoint-b"],
      excluded: [
        { endpoint_id: "endpoint-c", reason_code: "quality_floor", phase: "eligibility" },
      ],
      cache: { status: "miss", reason: "no_exact_entry" },
      attempts: [
        makeAttempt({
          attempt_id: "att_evidence",
          endpoint_id: "endpoint-a",
          outcome: "succeeded",
          reservation_state: "settled",
          settlement_state: "settled",
          reserved_usd: "1.2",
          settled_usd: "0.75",
          price_version: "7",
        }),
      ],
    });
    getRequest.mockResolvedValue(payload);
    render(<RequestInspector />);

    await user.type(screen.getByLabelText("Request ID"), "req_evidence");
    await user.click(screen.getByRole("button", { name: "Inspect request" }));

    const inspector = screen.getByRole("region", { name: "Owner request inspector" });
    expect(await within(inspector).findByText("corr_evidence")).toBeTruthy();
    expect(within(inspector).getByText("model-a")).toBeTruthy();
    expect(within(inspector).getByText("lowest_price")).toBeTruthy();
    expect(within(inspector).getByText("no_exact_entry")).toBeTruthy();
    expect(within(inspector).getAllByText("succeeded")).toHaveLength(2);

    const exclusions = within(inspector).getByRole("region", {
      name: "Endpoint eligibility exclusions",
    });
    expect(within(exclusions).getByText("endpoint-c")).toBeTruthy();
    expect(within(exclusions).getByText("quality_floor")).toBeTruthy();
    expect(within(exclusions).getByText("eligibility")).toBeTruthy();

    const attempts = within(inspector).getByRole("region", {
      name: "Provider attempts, reservations, and settlements; scroll horizontally for more columns",
    });
    expect(within(attempts).getByText("att_evidence")).toBeTruthy();
    expect(within(attempts).getByText("Reserved $1.20")).toBeTruthy();
    expect(within(attempts).getByText("Settled $0.75")).toBeTruthy();
  });

  it("Clear resets the request ID and removes the stored record", async () => {
    const user = userEvent.setup();
    getRequest.mockResolvedValue(makeRequestRecord({ id: "req_clear" }));
    render(<RequestInspector />);

    const input = screen.getByLabelText("Request ID") as HTMLInputElement;
    await user.type(input, "req_clear");
    await user.click(screen.getByRole("button", { name: "Inspect request" }));
    expect(await screen.findByRole("heading", { name: "req_clear" })).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Clear" }));

    expect(input.value).toBe("");
    expect(screen.queryByRole("heading", { name: "req_clear" })).toBeNull();
    expect(screen.getByText("No request loaded.")).toBeTruthy();
  });

  it.fails("PRODUCT-007: Clear resets the request ID and error after a failed inspection", async () => {
    const user = userEvent.setup();
    getRequest.mockRejectedValue(new Error("Stored record unavailable."));
    render(<RequestInspector />);

    const input = screen.getByLabelText("Request ID") as HTMLInputElement;
    await user.type(input, "req_error_clear");
    await user.click(screen.getByRole("button", { name: "Inspect request" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Stored record unavailable.");

    await user.click(screen.getByRole("button", { name: "Clear" }));

    expect(input.value).toBe("");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("No request loaded.")).toBeTruthy();
  });
});
