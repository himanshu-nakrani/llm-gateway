import { NextResponse } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { gatewayErrorResponse, listPolicies } from "@/lib/gateway-server";
import { GET } from "./route";

vi.mock("@/lib/gateway-server", () => ({
  gatewayErrorResponse: vi.fn(),
  listPolicies: vi.fn(),
}));

const listPoliciesMock = vi.mocked(listPolicies);
const gatewayErrorResponseMock = vi.mocked(gatewayErrorResponse);

beforeEach(() => {
  vi.resetAllMocks();
});

describe("P1 policy collection route", () => {
  it("returns the gateway policy payload as JSON", async () => {
    // Arrange
    const payload = { policies: [{ name: "policy-a", revisions: [] }] };
    listPoliciesMock.mockResolvedValue(payload);

    // Act
    const response = await GET();

    // Assert
    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toEqual(payload);
  });

  it("returns the mapped gateway error response", async () => {
    // Arrange
    const error = new Error("gateway failed");
    const errorResponse = NextResponse.json(
      { error: { code: "gateway_unreachable", message: "Gateway unavailable." } },
      { status: 502 },
    );
    listPoliciesMock.mockRejectedValue(error);
    gatewayErrorResponseMock.mockReturnValue(errorResponse);

    // Act
    const response = await GET();

    // Assert
    expect(response).toBe(errorResponse);
    expect(gatewayErrorResponseMock).toHaveBeenCalledExactlyOnceWith(error);
  });
});
