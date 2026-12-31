import { NextResponse } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { gatewayErrorResponse, rollbackPolicy } from "@/lib/gateway-server";
import { POST } from "./route";

vi.mock("@/lib/gateway-server", () => ({
  gatewayErrorResponse: vi.fn(),
  rollbackPolicy: vi.fn(),
}));

const rollbackPolicyMock = vi.mocked(rollbackPolicy);
const gatewayErrorResponseMock = vi.mocked(gatewayErrorResponse);

beforeEach(() => {
  vi.resetAllMocks();
});

function makeRollbackBody() {
  return {
    activate_revision: 2,
    base_revision: 3,
    base_deployment_version: 7,
  };
}

function makeRequest(rawBody: string): Request {
  return new Request("http://console.test/api/policies/policy-a/rollback", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: rawBody,
  });
}

describe("P0 policy rollback route", () => {
  it.each([
    { label: "malformed JSON", raw: "{" },
    { label: "an empty body", raw: "" },
    { label: "null", raw: "null" },
    { label: "an array", raw: "[]" },
    { label: "a string", raw: '"rollback"' },
    { label: "a number", raw: "42" },
    { label: "a boolean", raw: "true" },
  ])("rejects $label before calling the gateway", async ({ raw }) => {
    // Arrange
    rollbackPolicyMock.mockResolvedValue({ unexpected: "gateway call" });

    // Act
    const response = await POST(makeRequest(raw), {
      params: Promise.resolve({ name: "policy-a" }),
    });

    // Assert
    expect(response.status).toBe(400);
    await expect(response.json()).resolves.toEqual({
      error: {
        code: "invalid_request",
        message: "A JSON rollback request is required.",
      },
    });
    expect(rollbackPolicyMock).not.toHaveBeenCalled();
  });

  it("forwards a valid object and dynamic name and returns the rollback receipt", async () => {
    // Arrange
    const body = makeRollbackBody();
    const payload = { revision: 2, deployment_version: 9 };
    rollbackPolicyMock.mockResolvedValue(payload);

    // Act
    const response = await POST(makeRequest(JSON.stringify(body)), {
      params: Promise.resolve({ name: "policy /?#%" }),
    });

    // Assert
    expect(rollbackPolicyMock).toHaveBeenCalledExactlyOnceWith("policy /?#%", body);
    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toEqual(payload);
  });

  it("P1 returns the mapped gateway error response for a valid rollback", async () => {
    // Arrange
    const body = makeRollbackBody();
    const error = new Error("gateway failed");
    const errorResponse = NextResponse.json(
      { error: { code: "gateway_unreachable", message: "Gateway unavailable." } },
      { status: 502 },
    );
    rollbackPolicyMock.mockRejectedValue(error);
    gatewayErrorResponseMock.mockReturnValue(errorResponse);

    // Act
    const response = await POST(makeRequest(JSON.stringify(body)), {
      params: Promise.resolve({ name: "policy-a" }),
    });

    // Assert
    expect(response).toBe(errorResponse);
    expect(gatewayErrorResponseMock).toHaveBeenCalledExactlyOnceWith(error);
  });
});
