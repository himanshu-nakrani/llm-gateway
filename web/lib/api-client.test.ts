import { afterEach, describe, expect, it, vi } from "vitest";

import {
  makeAggregateRow,
  makePolicyDocument,
  makeRevision,
} from "../test/factories";
import { consoleApi } from "./api-client";
import type { PolicyRollback, PolicyUpdate } from "./types";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("consoleApi request contracts", () => {
  it("requests policies with JSON Accept and no-store caching", async () => {
    // Arrange
    const payload = { policies: [makeRevision()] };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify(payload), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const result = await consoleApi.listPolicies();

    // Assert
    expect(result).toEqual(payload);
    expect(fetchMock).toHaveBeenCalledWith("/api/policies", {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
  });

  it("requests the aggregates endpoint", async () => {
    // Arrange
    const payload = { aggregates: [makeAggregateRow()] };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify(payload), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const result = await consoleApi.listAggregates();

    // Assert
    expect(result).toEqual(payload);
    expect(fetchMock).toHaveBeenCalledWith("/api/aggregates", {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
  });

  it("encodes a request ID as one URL path segment", async () => {
    // Arrange
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify({ request_id: "req /?#%ü" }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    await consoleApi.getRequest("req /?#%ü");

    // Assert
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/requests/req%20%2F%3F%23%25%C3%BC",
      expect.objectContaining({ cache: "no-store" }),
    );
  });

  it("encodes a policy name and sends the update JSON body and headers", async () => {
    // Arrange
    const body: PolicyUpdate = {
      document: makePolicyDocument(),
      base_revision: 2,
      base_deployment_version: 7,
      cohort_percent: 25,
      activate_revision: 3,
    };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify({ revision: 3 }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    await consoleApi.updatePolicy("faq /?#%ü", body);

    // Assert
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [path, init] = fetchMock.mock.calls[0]!;
    expect(path).toBe("/api/policies/faq%20%2F%3F%23%25%C3%BC");
    expect(init).toMatchObject({
      method: "PUT",
      cache: "no-store",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
      },
    });
    expect(JSON.parse(String(init?.body))).toEqual(body);
  });

  it("encodes a policy name and sends the rollback JSON body and headers", async () => {
    // Arrange
    const body: PolicyRollback = {
      activate_revision: 2,
      base_revision: 3,
      base_deployment_version: 7,
    };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify({ revision: 2 }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    await consoleApi.rollbackPolicy("faq /?#%ü", body);

    // Assert
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [path, init] = fetchMock.mock.calls[0]!;
    expect(path).toBe("/api/policies/faq%20%2F%3F%23%25%C3%BC/rollback");
    expect(init).toMatchObject({
      method: "POST",
      cache: "no-store",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
      },
    });
    expect(JSON.parse(String(init?.body))).toEqual(body);
  });
});

describe("consoleApi failure contracts", () => {
  it("converts a network failure into a console-unreachable error", async () => {
    // Arrange
    const fetchMock = vi.fn<typeof fetch>().mockRejectedValue(
      new TypeError("network unavailable"),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const act = consoleApi.listPolicies();

    // Assert
    await expect(act).rejects.toMatchObject({
      name: "ConsoleApiError",
      message: "The console API could not be reached.",
      code: "console_unreachable",
    });
  });

  it("converts a response-body read failure into a console-unreachable error", async () => {
    // Arrange
    const response = new Response("{}", { status: 200 });
    vi.spyOn(response, "text").mockRejectedValue(new Error("body stream failed"));
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(response);
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const act = consoleApi.listAggregates();

    // Assert
    await expect(act).rejects.toMatchObject({
      name: "ConsoleApiError",
      message: "The console API could not be reached.",
      code: "console_unreachable",
    });
  });

  it("rejects malformed JSON in a successful response", async () => {
    // Arrange
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response("{not-json", { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const act = consoleApi.listPolicies();

    // Assert
    await expect(act).rejects.toMatchObject({
      name: "ConsoleApiError",
      message: "The console API returned a non-JSON response.",
    });
  });

  it("propagates backend status, code, correlation ID, message, and payload", async () => {
    // Arrange
    const payload = {
      error: {
        code: "revision_conflict",
        message: "The policy revision is stale.",
      },
      correlation_id: "corr-409",
    };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify(payload), { status: 409 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const act = consoleApi.updatePolicy("faq-public", {
      document: makePolicyDocument(),
      base_revision: 1,
      cohort_percent: null,
      activate_revision: null,
    });

    // Assert
    await expect(act).rejects.toMatchObject({
      name: "ConsoleApiError",
      message: "The policy revision is stale.",
      status: 409,
      code: "revision_conflict",
      correlationId: "corr-409",
      payload,
    });
  });

  it("uses HTTP metadata when an error response has malformed JSON", async () => {
    // Arrange
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response("upstream unavailable", { status: 502 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // Act
    const act = consoleApi.listAggregates();

    // Assert
    await expect(act).rejects.toMatchObject({
      name: "ConsoleApiError",
      message: "The console API returned HTTP 502.",
      status: 502,
      code: "console_api_error",
      correlationId: undefined,
    });
  });
});
