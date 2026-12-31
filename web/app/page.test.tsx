// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Page from "./page";
import Console from "@/components/Console";
import { ConsoleApiError } from "@/lib/errors";
import { listAggregates, listPolicies } from "@/lib/gateway-server";
import { makeAggregateRow, makePolicyDocument, makeRevision } from "@/test/factories";

vi.mock("@/components/Console", () => ({ default: vi.fn(() => null) }));
vi.mock("@/lib/gateway-server", () => ({
  listPolicies: vi.fn(),
  listAggregates: vi.fn(),
}));

const listPoliciesMock = vi.mocked(listPolicies);
const listAggregatesMock = vi.mocked(listAggregates);
const ConsoleMock = vi.mocked(Console);

beforeEach(() => {
  listPoliciesMock.mockReset();
  listAggregatesMock.mockReset();
  ConsoleMock.mockClear();
});

afterEach(cleanup);

describe("Page initial gateway loading", () => {
  it("preserves aggregates and maps a policy failure to the policy error prop", async () => {
    listPoliciesMock.mockRejectedValue(
      new ConsoleApiError("Policy gateway failed.", { correlationId: "corr_policy" }),
    );
    listAggregatesMock.mockResolvedValue({
      aggregates: [makeAggregateRow({ tenant_id: "tenant-available", requests: 17 })],
    });

    render(await Page());

    expect(ConsoleMock).toHaveBeenCalledTimes(1);
    const props = ConsoleMock.mock.calls[0][0];
    expect(props.initialPolicies).toEqual([]);
    expect(props.initialAggregates).toEqual([
      expect.objectContaining({ tenant_id: "tenant-available", requests: 17 }),
    ]);
    expect(props.initialPolicyError).toBe(
      "Policy gateway failed. Correlation ID: corr_policy.",
    );
    expect(props.initialAggregateError).toBeNull();
  });

  it("preserves policies and maps an aggregate failure to the aggregate error prop", async () => {
    const document = makePolicyDocument({ task_type: "support" });
    listPoliciesMock.mockResolvedValue({
      policies: [makeRevision({ revision: 4, document, is_current: true })],
    });
    listAggregatesMock.mockRejectedValue(new Error("Aggregate gateway failed."));

    render(await Page());

    expect(ConsoleMock).toHaveBeenCalledTimes(1);
    const props = ConsoleMock.mock.calls[0][0];
    expect(props.initialPolicies).toEqual([
      {
        name: "faq-public",
        revisions: [
          expect.objectContaining({
            revision: 4,
            is_current: true,
            document: expect.objectContaining({ task_type: "support" }),
          }),
        ],
      },
    ]);
    expect(props.initialAggregates).toEqual([]);
    expect(props.initialPolicyError).toBeNull();
    expect(props.initialAggregateError).toBe("Aggregate gateway failed.");
  });
});
