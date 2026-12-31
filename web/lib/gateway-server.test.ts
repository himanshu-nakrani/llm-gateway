import { afterEach, describe, expect, it, vi } from "vitest";
import { makePolicyDocument } from "@/test/factories";
import { ConsoleApiError } from "./errors";
import {
  gatewayErrorResponse,
  getRequest,
  listAggregates,
  listPolicies,
  rollbackPolicy,
  updatePolicy,
} from "./gateway-server";

vi.mock("server-only", () => ({}));

function arrangeGateway(
  baseUrl = "https://gateway.test",
  adminToken = "admin-token",
  ownerToken = "owner-token",
): void {
  vi.stubEnv("GATEWAY_BASE_URL", baseUrl);
  vi.stubEnv("GATEWAY_ADMIN_TOKEN", adminToken);
  vi.stubEnv("GATEWAY_OWNER_TOKEN", ownerToken);
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function arrangeFetch(result: Response | Error = jsonResponse({})) {
  const fetchMock = vi.fn<typeof fetch>();
  if (result instanceof Error) {
    fetchMock.mockRejectedValue(result);
  } else {
    fetchMock.mockResolvedValue(result);
  }
  const signal = new AbortController().signal;
  const timeoutMock = vi.spyOn(AbortSignal, "timeout").mockReturnValue(signal);
  vi.stubGlobal("fetch", fetchMock);
  return { fetchMock, signal, timeoutMock };
}

async function rejectionOf(promise: Promise<unknown>): Promise<unknown> {
  try {
    await promise;
  } catch (error) {
    return error;
  }
  throw new Error("Expected the gateway call to reject.");
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("P0 gateway credential and mutation contracts", () => {
  it.each([
    { name: "policy listing", call: listPolicies, path: "/v1/policies" },
    { name: "aggregate listing", call: listAggregates, path: "/v1/ops/aggregates" },
  ])("uses only the admin credential for $name", async ({ call, path }) => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();

    // Act
    await call();

    // Assert
    const [input, init] = fetchMock.mock.calls[0];
    expect(String(input)).toBe(`https://gateway.test${path}`);
    expect(init?.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer admin-token",
    });
  });

  it("uses the owner credential instead of the admin credential for request inspection", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();

    // Act
    await getRequest("req-123");

    // Assert
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer owner-token",
    });
  });

  it.each([
    { label: "empty", value: "" },
    { label: "space-only", value: "   " },
    { label: "Unicode-whitespace", value: "\t\n" },
  ])("rejects a $label owner credential without falling back to admin", async ({ value }) => {
    // Arrange
    arrangeGateway("https://gateway.test", "admin-token", value);
    const { fetchMock } = arrangeFetch();

    // Act
    const error = await rejectionOf(getRequest("req-123"));

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 500,
      code: "console_not_configured",
      message:
        "Request inspection requires GATEWAY_BASE_URL and a nonblank GATEWAY_OWNER_TOKEN.",
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("encodes a request ID as one dynamic path segment", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();

    // Act
    await getRequest("req /?#%");

    // Assert
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      "https://gateway.test/v1/requests/req%20%2F%3F%23%25",
    );
  });

  it("encodes a policy name as one dynamic update path segment", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();
    const body = {
      document: makePolicyDocument(),
      base_revision: 2,
      cohort_percent: null,
      activate_revision: null,
    };

    // Act
    await updatePolicy("policy /?#%", body);

    // Assert
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      "https://gateway.test/v1/policies/policy%20%2F%3F%23%25",
    );
  });

  it("encodes a policy name as one dynamic rollback path segment", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();

    // Act
    await rollbackPolicy("policy /?#%", {
      activate_revision: 2,
      base_revision: 3,
      base_deployment_version: 7,
    });

    // Assert
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      "https://gateway.test/v1/policies/policy%20%2F%3F%23%25/rollback",
    );
  });

  it("sends policy updates as admin-authenticated JSON PUT requests", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();
    const body = {
      document: makePolicyDocument(),
      base_revision: 2,
      cohort_percent: 100,
      activate_revision: 3,
    };

    // Act
    await updatePolicy("policy-a", body);

    // Assert
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.method).toBe("PUT");
    expect(init?.body).toBe(JSON.stringify(body));
    expect(init?.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer admin-token",
      "Content-Type": "application/json",
    });
  });

  it("sends policy rollbacks as admin-authenticated JSON POST requests", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock } = arrangeFetch();
    const body = {
      activate_revision: 2,
      base_revision: 3,
      base_deployment_version: 7,
    };

    // Act
    await rollbackPolicy("policy-a", body);

    // Assert
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.method).toBe("POST");
    expect(init?.body).toBe(JSON.stringify(body));
    expect(init?.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer admin-token",
      "Content-Type": "application/json",
    });
  });
});

describe("P1 gateway URL and fetch contracts", () => {
  it.each(["http", "https"])("accepts an %s base URL and removes trailing slashes", async (protocol) => {
    // Arrange
    arrangeGateway(`${protocol}://gateway.test///`);
    const { fetchMock } = arrangeFetch();

    // Act
    await listPolicies();

    // Assert
    expect(String(fetchMock.mock.calls[0][0])).toBe(
      `${protocol}://gateway.test/v1/policies`,
    );
  });

  it("rejects a non-HTTP base URL before contacting the gateway", async () => {
    // Arrange
    arrangeGateway("ftp://gateway.test");
    const { fetchMock } = arrangeFetch();

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 500,
      code: "console_not_configured",
      message: "GATEWAY_BASE_URL must use HTTP or HTTPS.",
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a malformed base URL before contacting the gateway", async () => {
    // Arrange
    arrangeGateway("not a valid URL");
    const { fetchMock } = arrangeFetch();

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 500,
      code: "console_not_configured",
      message: "GATEWAY_BASE_URL is not a valid URL.",
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("disables caching and redirects and applies the ten-second timeout signal", async () => {
    // Arrange
    arrangeGateway();
    const { fetchMock, signal, timeoutMock } = arrangeFetch();

    // Act
    await listPolicies();

    // Assert
    const [, init] = fetchMock.mock.calls[0];
    expect(timeoutMock).toHaveBeenCalledExactlyOnceWith(10_000);
    expect(init).toMatchObject({
      method: "GET",
      cache: "no-store",
      redirect: "error",
      signal,
    });
  });
});

describe("P1 gateway response and error contracts", () => {
  it.each([
    { label: "network", makeError: () => new TypeError("socket closed") },
    {
      label: "timeout",
      makeError: () => new DOMException("timed out", "TimeoutError"),
    },
  ])("maps a fetch $label failure to gateway_unreachable", async ({ makeError }) => {
    // Arrange
    arrangeGateway();
    arrangeFetch(makeError());

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 502,
      code: "gateway_unreachable",
      message: "The gateway could not be reached or did not respond in time.",
    });
  });

  it("maps a response body-read failure to gateway_unreachable", async () => {
    // Arrange
    arrangeGateway();
    const response = {
      ok: true,
      status: 200,
      text: vi.fn().mockRejectedValue(new Error("body stream failed")),
    } as unknown as Response;
    arrangeFetch(response);

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 502,
      code: "gateway_unreachable",
      message: "The gateway could not be reached or did not respond in time.",
    });
  });

  it("rejects malformed JSON in a successful gateway response", async () => {
    // Arrange
    arrangeGateway();
    arrangeFetch(new Response("not-json", { status: 200 }));

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 502,
      code: "invalid_gateway_response",
      message: "The gateway returned a non-JSON response.",
    });
  });

  it("preserves the backend status when an error response has malformed JSON", async () => {
    // Arrange
    arrangeGateway();
    arrangeFetch(new Response("bad gateway", { status: 503 }));

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 503,
      code: "gateway_error",
      message: "The gateway returned HTTP 503.",
    });
  });

  it("returns a successful backend JSON payload unchanged", async () => {
    // Arrange
    arrangeGateway();
    const payload = { policies: [{ name: "policy-a", revisions: [] }] };
    arrangeFetch(jsonResponse(payload));

    // Act
    const result = await listPolicies();

    // Assert
    expect(result).toEqual(payload);
  });

  it("preserves backend error status, fields, payload, and correlation ID", async () => {
    // Arrange
    arrangeGateway();
    const payload = {
      error: { code: "rate_limited", message: "Slow down." },
      correlation_id: "corr-123",
      details: { retry_after: 30 },
    };
    arrangeFetch(jsonResponse(payload, 429));

    // Act
    const error = await rejectionOf(listPolicies());

    // Assert
    expect(error).toBeInstanceOf(ConsoleApiError);
    expect(error).toMatchObject({
      status: 429,
      code: "rate_limited",
      message: "Slow down.",
      correlationId: "corr-123",
      payload,
    });
  });

  it("returns the original backend error payload and status", async () => {
    // Arrange
    const payload = {
      error: { code: "rate_limited", message: "Slow down." },
      correlation_id: "corr-123",
    };
    const error = new ConsoleApiError("Slow down.", {
      status: 429,
      code: "rate_limited",
      correlationId: "corr-123",
      payload,
    });

    // Act
    const response = gatewayErrorResponse(error);

    // Assert
    expect(response.status).toBe(429);
    await expect(response.json()).resolves.toEqual(payload);
  });

  it("includes the correlation ID in a normalized gateway error response", async () => {
    // Arrange
    const error = new ConsoleApiError("Gateway unavailable.", {
      status: 503,
      code: "gateway_error",
      correlationId: "corr-456",
    });

    // Act
    const response = gatewayErrorResponse(error);

    // Assert
    expect(response.status).toBe(503);
    await expect(response.json()).resolves.toEqual({
      error: { code: "gateway_error", message: "Gateway unavailable." },
      correlation_id: "corr-456",
    });
  });

  it("maps an unexpected exception to a generic 500 response", async () => {
    // Arrange
    const error = new Error("unexpected failure");

    // Act
    const response = gatewayErrorResponse(error);

    // Assert
    expect(response.status).toBe(500);
    await expect(response.json()).resolves.toEqual({
      error: {
        code: "console_error",
        message: "The console could not complete the request.",
      },
    });
  });
});
