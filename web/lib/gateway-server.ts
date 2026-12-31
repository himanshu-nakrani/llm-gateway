import "server-only";

import { NextResponse } from "next/server";
import { ConsoleApiError } from "./errors";
import type { PolicyRollback, PolicyUpdate } from "./types";

type Credential = "admin" | "owner";

async function gatewayFetch(
  path: string,
  options: {
    method?: "GET" | "PUT" | "POST";
    body?: unknown;
    credential?: Credential;
  } = {},
): Promise<unknown> {
  const baseUrl = process.env.GATEWAY_BASE_URL;
  const adminToken = process.env.GATEWAY_ADMIN_TOKEN;
  const ownerToken = process.env.GATEWAY_OWNER_TOKEN;
  const token =
    options.credential === "owner"
      ? ownerToken?.trim()
        ? ownerToken
        : undefined
      : adminToken;

  if (!baseUrl || !token) {
    throw new ConsoleApiError(
      options.credential === "owner"
        ? "Request inspection requires GATEWAY_BASE_URL and a nonblank GATEWAY_OWNER_TOKEN."
        : "The console server is missing GATEWAY_BASE_URL or its gateway credential.",
      { status: 500, code: "console_not_configured" },
    );
  }

  let url: URL;
  try {
    url = new URL(`${baseUrl.replace(/\/+$/, "")}${path}`);
  } catch {
    throw new ConsoleApiError("GATEWAY_BASE_URL is not a valid URL.", {
      status: 500,
      code: "console_not_configured",
    });
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new ConsoleApiError("GATEWAY_BASE_URL must use HTTP or HTTPS.", {
      status: 500,
      code: "console_not_configured",
    });
  }

  const headers: Record<string, string> = {
    Accept: "application/json",
    Authorization: `Bearer ${token}`,
  };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";

  let response: Response;
  try {
    response = await fetch(url, {
      method: options.method ?? "GET",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
  } catch {
    throw new ConsoleApiError(
      "The gateway could not be reached or did not respond in time.",
      { status: 502, code: "gateway_unreachable" },
    );
  }

  let text: string;
  try {
    text = await response.text();
  } catch {
    throw new ConsoleApiError(
      "The gateway could not be reached or did not respond in time.",
      { status: 502, code: "gateway_unreachable" },
    );
  }
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text) as unknown;
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const body =
      payload !== null && typeof payload === "object" && !Array.isArray(payload)
        ? (payload as Record<string, unknown>)
        : {};
    const error =
      body.error !== null && typeof body.error === "object" && !Array.isArray(body.error)
        ? (body.error as Record<string, unknown>)
        : {};
    throw new ConsoleApiError(
      typeof error.message === "string"
        ? error.message
        : `The gateway returned HTTP ${response.status}.`,
      {
        status: response.status,
        code: typeof error.code === "string" ? error.code : "gateway_error",
        correlationId:
          typeof body.correlation_id === "string" ? body.correlation_id : undefined,
        payload: payload ?? undefined,
      },
    );
  }

  if (text && payload === null) {
    throw new ConsoleApiError("The gateway returned a non-JSON response.", {
      status: 502,
      code: "invalid_gateway_response",
    });
  }
  return payload;
}

export function listPolicies(): Promise<unknown> {
  return gatewayFetch("/v1/policies", { credential: "admin" });
}

export function listAggregates(): Promise<unknown> {
  return gatewayFetch("/v1/ops/aggregates", { credential: "admin" });
}

export function getRequest(id: string): Promise<unknown> {
  return gatewayFetch(`/v1/requests/${encodeURIComponent(id)}`, {
    credential: "owner",
  });
}

export function updatePolicy(name: string, body: PolicyUpdate): Promise<unknown> {
  return gatewayFetch(`/v1/policies/${encodeURIComponent(name)}`, {
    method: "PUT",
    credential: "admin",
    body,
  });
}

export function rollbackPolicy(
  name: string,
  body: PolicyRollback,
): Promise<unknown> {
  return gatewayFetch(`/v1/policies/${encodeURIComponent(name)}/rollback`, {
    method: "POST",
    credential: "admin",
    body,
  });
}

export function gatewayErrorResponse(error: unknown): NextResponse {
  if (error instanceof ConsoleApiError) {
    const status = error.status ?? 500;
    if (
      error.payload !== null &&
      typeof error.payload === "object" &&
      !Array.isArray(error.payload)
    ) {
      return NextResponse.json(error.payload, { status });
    }
    return NextResponse.json(
      {
        error: {
          code: error.code ?? "console_error",
          message: error.message,
        },
        ...(error.correlationId ? { correlation_id: error.correlationId } : {}),
      },
      { status },
    );
  }

  return NextResponse.json(
    {
      error: {
        code: "console_error",
        message: "The console could not complete the request.",
      },
    },
    { status: 500 },
  );
}
