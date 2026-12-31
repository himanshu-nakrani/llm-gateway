import { NextResponse } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { gatewayErrorResponse, getRequest } from "@/lib/gateway-server";
import { GET } from "./route";

vi.mock("@/lib/gateway-server", () => ({
  gatewayErrorResponse: vi.fn(),
  getRequest: vi.fn(),
}));

const getRequestMock = vi.mocked(getRequest);
const gatewayErrorResponseMock = vi.mocked(gatewayErrorResponse);

beforeEach(() => {
  vi.resetAllMocks();
});

describe("request inspection route", () => {
  it("P0 forwards the complete dynamic request ID and returns the owner payload", async () => {
    // Arrange
    const payload = { request: { id: "req /?#%", tenant_id: "tenant-a" } };
    getRequestMock.mockResolvedValue(payload);

    // Act
    const response = await GET(new Request("http://console.test/api/requests/req"), {
      params: Promise.resolve({ id: "req /?#%" }),
    });

    // Assert
    expect(getRequestMock).toHaveBeenCalledExactlyOnceWith("req /?#%");
    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toEqual(payload);
  });

  it("P1 returns the mapped gateway error response", async () => {
    // Arrange
    const error = new Error("gateway failed");
    const errorResponse = NextResponse.json(
      { error: { code: "gateway_unreachable", message: "Gateway unavailable." } },
      { status: 502 },
    );
    getRequestMock.mockRejectedValue(error);
    gatewayErrorResponseMock.mockReturnValue(errorResponse);

    // Act
    const response = await GET(new Request("http://console.test/api/requests/req"), {
      params: Promise.resolve({ id: "req-123" }),
    });

    // Assert
    expect(response).toBe(errorResponse);
    expect(gatewayErrorResponseMock).toHaveBeenCalledExactlyOnceWith(error);
  });
});
