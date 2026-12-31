import { NextResponse } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { gatewayErrorResponse, updatePolicy } from "@/lib/gateway-server";
import { makePolicyDocument } from "@/test/factories";
import { PUT } from "./route";

vi.mock("@/lib/gateway-server", () => ({
  gatewayErrorResponse: vi.fn(),
  updatePolicy: vi.fn(),
}));

const updatePolicyMock = vi.mocked(updatePolicy);
const gatewayErrorResponseMock = vi.mocked(gatewayErrorResponse);

beforeEach(() => {
  vi.resetAllMocks();
});

function makeUpdateBody() {
  return {
    document: makePolicyDocument(),
    base_revision: 2,
    cohort_percent: 100,
    activate_revision: 3,
  };
}

function makeRequest(rawBody: string): Request {
  return new Request("http://console.test/api/policies/policy-a", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: rawBody,
  });
}

describe("P0 policy update route", () => {
  it.each([
    { label: "malformed JSON", raw: "{" },
    { label: "an empty body", raw: "" },
    { label: "null", raw: "null" },
    { label: "an array", raw: "[]" },
    { label: "a string", raw: '"policy"' },
    { label: "a number", raw: "42" },
    { label: "a boolean", raw: "true" },
  ])("rejects $label before calling the gateway", async ({ raw }) => {
    // Arrange
    updatePolicyMock.mockResolvedValue({ unexpected: "gateway call" });

    // Act
    const response = await PUT(makeRequest(raw), {
      params: Promise.resolve({ name: "policy-a" }),
    });

    // Assert
    expect(response.status).toBe(400);
    await expect(response.json()).resolves.toEqual({
      error: {
        code: "invalid_request",
        message: "A JSON policy update is required.",
      },
    });
    expect(updatePolicyMock).not.toHaveBeenCalled();
  });

  it("forwards a valid object and dynamic name and returns the mutation receipt", async () => {
    // Arrange
    const body = makeUpdateBody();
    const payload = { revision: 3, deployment_version: 8 };
    updatePolicyMock.mockResolvedValue(payload);

    // Act
    const response = await PUT(makeRequest(JSON.stringify(body)), {
      params: Promise.resolve({ name: "policy /?#%" }),
    });

    // Assert
    expect(updatePolicyMock).toHaveBeenCalledExactlyOnceWith("policy /?#%", body);
    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toEqual(payload);
  });

  it("P1 returns the mapped gateway error response for a valid update", async () => {
    // Arrange
    const body = makeUpdateBody();
    const error = new Error("gateway failed");
    const errorResponse = NextResponse.json(
      { error: { code: "gateway_unreachable", message: "Gateway unavailable." } },
      { status: 502 },
    );
    updatePolicyMock.mockRejectedValue(error);
    gatewayErrorResponseMock.mockReturnValue(errorResponse);

    // Act
    const response = await PUT(makeRequest(JSON.stringify(body)), {
      params: Promise.resolve({ name: "policy-a" }),
    });

    // Assert
    expect(response).toBe(errorResponse);
    expect(gatewayErrorResponseMock).toHaveBeenCalledExactlyOnceWith(error);
  });
});
